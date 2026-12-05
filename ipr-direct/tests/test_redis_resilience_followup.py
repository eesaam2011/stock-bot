import asyncio
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from redis.exceptions import TimeoutError as RedisTimeout

from ipr.journal_worker import JournalWorker
from ipr.observability import Diagnostics, RedisTelemetry
from ipr.redis_read_recovery import (EpochBarrier, EpochPaused, RedisReadExpired, RedisReadRecovery,
                                     RedisReadTimeout, read_failure, read_only,
                                     tracked_worker)
from r4a.guards import SafetyStop
from r4a.runtime import Runtime
from r9core.chain import ChainFailure
from ws_ingress import BoundedWSIngress, IngressBacklogError, ReadWitness


class ReadClassification(unittest.TestCase):
    def test_read_allowlist_tags_only_confirmed_commands(self):
        for name in ("get", "mget", "scan", "hget", "hmget", "time", "exists", "pttl"):
            with self.subTest(command=name):
                raw = Mock(side_effect=RedisTimeout("fixture"))
                client = RedisTelemetry(SimpleNamespace(**{name: raw}), Diagnostics())
                with self.assertRaises(RedisReadTimeout):
                    getattr(client, name)("fixture")
                self.assertEqual(raw.call_count, 1)

    def test_write_and_unproven_script_never_classified_as_read(self):
        for name in ("set", "hset", "eval", "evalsha", "incr", "delete"):
            with self.subTest(command=name):
                raw = Mock(side_effect=RedisTimeout("fixture"))
                client = RedisTelemetry(SimpleNamespace(**{name: raw}), Diagnostics())
                with self.assertRaises(RedisTimeout) as caught:
                    getattr(client, name)("unknown")
                self.assertIs(type(caught.exception), RedisTimeout)
                self.assertEqual(raw.call_count, 1)

    def test_exact_chain_read_scripts_and_near_match(self):
        self.assertTrue(read_only("eval", ("return redis.call('HLEN',KEYS[1])",)))
        self.assertTrue(read_only("eval", ("return redis.call('EXISTS',KEYS[1])",)))
        self.assertFalse(read_only("eval", ("return redis.call('HLEN',KEYS[1]); OTHER",)))

    def test_wrapped_read_and_ambiguous_verification_are_distinct(self):
        timeout = RedisReadTimeout("GET")
        read = ChainFailure("CHAIN2_READ_FAILED")
        read.__cause__ = timeout
        write = ChainFailure("CHAIN2_COMMIT_OUTCOME_UNKNOWN")
        write.__cause__ = read
        self.assertIs(read_failure(read), timeout)
        self.assertIsNone(read_failure(write))


class EpochTests(unittest.IsolatedAsyncioTestCase):
    def runtime(self):
        r = SimpleNamespace(ws=None, stop=asyncio.Event(), clock=time.monotonic,
                            check_session=Mock(), revoke=Mock(),
                            leader=SimpleNamespace(require_current=Mock()),
                            a=SimpleNamespace(transport_trusted=False))
        r.redis_read_recovery = RedisReadRecovery(r)
        return r

    async def test_old_executor_job_survives_awaiter_cancellation_in_barrier(self):
        r = self.runtime()
        barrier = r.redis_read_recovery.barrier
        started, release = threading.Event(), threading.Event()
        def work():
            started.set()
            release.wait(3)
        waiter = asyncio.create_task(tracked_worker(r, work))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            barrier.pause()
            with self.assertRaises(EpochPaused):
                barrier.open()
            recovering = asyncio.create_task(r.redis_read_recovery.recover())
            await asyncio.sleep(.025)
            self.assertFalse(recovering.done())
            r.leader.require_current.assert_not_called()
            release.set()
            await asyncio.wait_for(recovering, 2)
            r.leader.require_current.assert_called_once()
            self.assertTrue(r.redis_read_recovery.suspended)
        finally:
            release.set()

    async def test_queued_old_ticket_cannot_run_after_new_epoch_opens(self):
        barrier = EpochBarrier()
        old = barrier.ticket()
        barrier.pause()
        barrier.open()
        effect = Mock()
        with self.assertRaises(EpochPaused):
            barrier.run(old, effect)
        effect.assert_not_called()
        barrier.run(barrier.ticket(), effect)
        effect.assert_called_once()

    async def test_paused_epoch_cannot_start_new_sender_or_write_job(self):
        r = self.runtime()
        r.redis_read_recovery.barrier.pause()
        effect = Mock()
        with self.assertRaises(EpochPaused):
            await tracked_worker(r, effect)
        effect.assert_not_called()

    async def test_waiting_journal_retains_original_ticket(self):
        r = self.runtime()
        lane = JournalWorker(r)
        effect = Mock()
        try:
            async with lane.lock:
                job = asyncio.create_task(lane.run(effect))
                await asyncio.sleep(0)
                barrier = r.redis_read_recovery.barrier
                barrier.pause()
                barrier.open()
            with self.assertRaises(EpochPaused):
                await job
            effect.assert_not_called()
        finally:
            lane.close()

    async def test_ambiguous_marker_never_reopens_even_with_clean_probe(self):
        r = self.runtime()
        recovery = r.redis_read_recovery
        recovery.note_ambiguous()
        with self.assertRaisesRegex(RuntimeError, "WRITE_OUTCOME_UNKNOWN"):
            await recovery.recover()
        self.assertFalse(recovery.ready.is_set())

    async def test_renew_read_timeout_contained_before_mutation(self):
        r = self.runtime()
        r.leader.renew = Mock(side_effect=lambda: r.stop.set())
        r.leader.require_current.side_effect = [RedisReadTimeout("MGET"), None, None]
        r.worker = lambda fn, *args: tracked_worker(r, fn, *args)
        with patch("r4a.runtime.asyncio.sleep", new=unittest.mock.AsyncMock()):
            await Runtime._renew(r)
        r.leader.renew.assert_called_once()
        self.assertEqual(r.leader.require_current.call_count, 3)

    async def test_renew_write_timeout_escapes_without_retry(self):
        r = self.runtime()
        r.leader.renew = Mock(side_effect=RedisTimeout("expired reply"))
        r.worker = lambda fn, *args: tracked_worker(r, fn, *args)
        with self.assertRaises(RedisTimeout) as caught:
            await Runtime._renew(r)
        self.assertIs(type(caught.exception), RedisTimeout)
        r.leader.renew.assert_called_once()

    async def test_read_failure_at_task_boundary_rejoins_from_new_epoch(self):
        r = self.runtime()
        supervisor = r.redis_read_recovery
        iterations = []
        async def task():
            iterations.append(supervisor.barrier.ticket())
            if len(iterations) == 1:
                error = ChainFailure("CHAIN2_READ_FAILED")
                raise error from RedisReadTimeout("HGET")
            return "done"
        self.assertEqual(await supervisor.supervise(task), "done")
        self.assertEqual(iterations, [0, 1])

    async def test_telemetry_invalidates_epoch_for_mutating_eval_timeout(self):
        r = self.runtime()
        supervisor = r.redis_read_recovery
        supervisor.loop = asyncio.get_running_loop()
        write = Mock(side_effect=RedisTimeout("fixture"))
        client = RedisTelemetry(SimpleNamespace(eval=write), Diagnostics())
        client._read_recovery = supervisor
        with self.assertRaises(RedisTimeout):
            await tracked_worker(r, client.eval, "mutating script", 1, "fixture")
        await asyncio.sleep(0)
        self.assertTrue(supervisor.ambiguous)
        self.assertFalse(supervisor.ready.is_set())
        self.assertIsNone(supervisor.pending)
        write.assert_called_once()


class AgeRace(unittest.IsolatedAsyncioTestCase):
    async def test_late_read_signal_drains_and_requires_transport_and_scan(self):
        r = EpochTests().runtime()
        recovery = r.redis_read_recovery
        error = RedisReadExpired("expired item")
        recovery.note_timeout(error)
        self.assertFalse(recovery.ready.is_set())
        self.assertTrue(recovery.suspended)
        await recovery.handle(error)
        self.assertTrue(recovery.ready.is_set())
        self.assertFalse(recovery.scan_allowed())
        r.a.transport_trusted = True
        self.assertTrue(recovery.suspended)
        recovery.scan_succeeded()
        self.assertFalse(recovery.suspended)

    async def test_success_after_deadline_before_watchdog_tick_is_rejected(self):
        witness = ReadWitness(15.0)
        witness.begin()
        with patch("ws_ingress.time.monotonic", return_value=15.001):
            with self.assertRaises(RedisReadExpired):
                witness.succeed()
        with self.assertRaises(RedisReadExpired):
            witness.reject_if_expired()

    async def race(self, outcome, attempt_after_read=None):
        release, reading = threading.Event(), threading.Event()
        offsets = [0.]
        original_clock = time.monotonic
        def command(key):
            reading.set()
            release.wait(3)
            if outcome is not None:
                raise outcome
        raw = RedisTelemetry(SimpleNamespace(get=command, set=attempt_after_read), Diagnostics())
        def on_bar(*args):
            if attempt_after_read is None:
                return raw.get("fixture")
            try:
                raw.get("fixture")
            except RedisReadExpired:
                raw.set("fixture", "value")
        pipeline = SimpleNamespace(_decision_lock=threading.RLock(), on_bar=on_bar)
        revoke = Mock()
        port = SimpleNamespace(on_stream_message=Mock())
        ingress = BoundedWSIngress(pipeline, port, lambda: True, on_gap=revoke, logger=Mock())
        source_clock = SimpleNamespace(monotonic=lambda: original_clock()+offsets[0])
        with patch("ws_ingress.time", source_clock):
            await ingress.begin()
            try:
                ingress.submit("BAR", {"S": "X"}, None)
                self.assertTrue(await asyncio.to_thread(reading.wait, 2))
                offsets[0] = 5.2
                for _ in range(100):
                    if ingress._age_pending:
                        break
                    await asyncio.sleep(.01)
                self.assertTrue(ingress._age_pending)
                self.assertFalse(ingress.accepting)
                self.assertFalse(ingress.failure.done())
                ingress.submit("BAR", {"S": "Y"}, None)
                self.assertEqual(ingress.q.qsize(), 0)
                release.set()
                error = await asyncio.wait_for(ingress.wait_failure(), 2)
                return error, port
            finally:
                release.set()
                await ingress.end()

    async def test_age_closes_admission_but_late_read_timeout_gets_classified(self):
        err, port = await self.race(RedisTimeout("socket"))
        self.assertIsInstance(err, RedisReadTimeout)
        port.on_stream_message.assert_not_called()

    async def test_late_success_rejects_item_with_recoverable_signal(self):
        err, port = await self.race(None)
        self.assertIsInstance(err, RedisReadExpired)
        self.assertIs(read_failure(err), err)
        port.on_stream_message.assert_not_called()

    async def test_unrelated_failure_is_not_upgraded_to_redis_read_timeout(self):
        err, _ = await self.race(SafetyStop("unrelated"))
        self.assertIsInstance(err, SafetyStop)

    async def test_expired_read_cannot_start_followup_write_even_if_caught(self):
        write = Mock()
        err, _ = await self.race(None, attempt_after_read=write)
        self.assertIsInstance(err, RedisReadExpired)
        write.assert_not_called()
