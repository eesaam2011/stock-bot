import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
import threading
import time
import unittest
from unittest.mock import Mock

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeout

from ipr.journal_worker import JournalWorker
from ipr.redis_read_recovery import LeadershipReadTimeout, RedisReadRecovery
from r4a.redis_ports import LeaseBackend
from dintegration.bridge import OriginalBridge
from leadership import NotLeader
from ws_ingress import BoundedWSIngress, IngressBacklogError
from r9core.chain import ChainFailure
import test_r9_core


class ReadClassification(unittest.TestCase):
    def backend(self, response=None, failure=None):
        redis = Mock()
        redis.mget.return_value = response
        redis.mget.side_effect = failure
        return LeaseBackend(redis), redis

    def test_owner_and_generation_share_one_mget(self):
        backend, redis = self.backend([b"owner", b"9"])
        self.assertEqual(backend.current_identity(), ("owner", 9))
        self.assertEqual(len(redis.mget.call_args.args[0]), 2)

    def test_absent_lease_preserved(self):
        backend, _ = self.backend([None, None])
        self.assertEqual(backend.current_identity(), (None, 0))

    def test_timeout_marks_only_the_read(self):
        backend, redis = self.backend(failure=RedisTimeout("socket"))
        with self.assertRaises(LeadershipReadTimeout) as caught:
            backend.current_identity()
        self.assertIsInstance(caught.exception.__cause__, RedisTimeout)
        self.assertEqual(redis.mget.call_count, 1)

    def test_connection_error_is_not_read_timeout(self):
        backend, _ = self.backend(failure=RedisConnectionError("socket"))
        with self.assertRaises(RedisConnectionError):
            backend.current_identity()


class Recovery(unittest.IsolatedAsyncioTestCase):
    def runtime(self, steps, failure=None, trusted=False):
        timeline = []
        polls = iter(steps)
        r = SimpleNamespace(ws=None, stop=asyncio.Event(), clock=lambda: next(polls),
                            a=SimpleNamespace(transport_trusted=trusted))
        r.revoke = lambda reason: timeline.append(reason)
        r.check_session = Mock()
        r.leader = SimpleNamespace(require_current=Mock(side_effect=failure))
        return r, timeline

    async def test_first_confirmed_read_leaves_alerts_suspended(self):
        r, timeline = self.runtime([0, 1, 6])
        recovery = RedisReadRecovery(r)
        await recovery.recover()
        self.assertEqual(timeline, ["REDIS_LEADERSHIP_READ_TIMEOUT"])
        self.assertTrue(recovery.ready.is_set())
        self.assertTrue(recovery.suspended)
        self.assertFalse(recovery.scan_allowed())

    async def test_transport_and_scan_are_both_needed(self):
        r, _ = self.runtime([0, 1, 30])
        recovery = RedisReadRecovery(r)
        await recovery.recover()
        recovery.scan_succeeded()
        self.assertTrue(recovery.suspended)
        r.a.transport_trusted = True
        recovery.scan_succeeded()
        self.assertFalse(recovery.suspended)

    async def test_late_probe_success_cannot_reopen(self):
        r, _ = self.runtime([0, 119, 121])
        recovery = RedisReadRecovery(r)
        with self.assertRaisesRegex(LeadershipReadTimeout, "DEADLINE"):
            await recovery.recover()
        self.assertFalse(recovery.ready.is_set())

    async def test_non_timeout_probe_failure_escapes(self):
        r, _ = self.runtime([0, 2], failure=ValueError("changed"))
        recovery = RedisReadRecovery(r)
        with self.assertRaisesRegex(ValueError, "changed"):
            await recovery.recover()
        self.assertTrue(recovery.suspended)

    async def test_close_precedes_probe(self):
        r, timeline = self.runtime([0, 1, 2])
        recovery = RedisReadRecovery(r)
        async def close():
            self.assertTrue(recovery.suspended)
            timeline.append("closed")
        r.ws = SimpleNamespace(close=close)
        r.leader.require_current.side_effect = lambda: timeline.append("probe")
        await recovery.recover()
        self.assertEqual(timeline, ["REDIS_LEADERSHIP_READ_TIMEOUT", "closed", "probe"])

    async def test_shutdown_wakes_waiters(self):
        r, _ = self.runtime([0])
        r.stop.set()
        recovery = RedisReadRecovery(r)
        await recovery.recover()
        self.assertTrue(recovery.ready.is_set())
        r.leader.require_current.assert_not_called()


class JournalLane(unittest.IsolatedAsyncioTestCase):
    async def test_run_from_another_thread(self):
        lane = JournalWorker()
        try:
            actual = await lane.run(threading.get_ident)
            self.assertNotEqual(actual, threading.get_ident())
        finally:
            lane.close()

    async def test_cancel_waits_for_inflight_operation(self):
        lane = JournalWorker()
        started, release = threading.Event(), threading.Event()
        def write():
            started.set()
            release.wait(2)
        try:
            task = asyncio.create_task(lane.run(write))
            await asyncio.to_thread(started.wait, 2)
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            release.set()
            lane.close()

    async def test_failure_is_delivered_to_waiter(self):
        lane = JournalWorker()
        try:
            with self.assertRaisesRegex(ValueError, "fenced"):
                await lane.run(Mock(side_effect=ValueError("fenced")))
        finally:
            lane.close()


class AmbiguousChain(unittest.TestCase):
    def test_ack_lost_after_append_confirmed_from_exact_canonical_state(self):
        redis, _, chain = test_r9_core.ChainTests().fixture()
        original = redis.eval
        writes = []
        def execute(script, *args):
            result = original(script, *args)
            if script.startswith("\n-- chain2 commit"):
                writes.append(script)
                raise RedisTimeout("response lost")
            return result
        redis.eval = execute
        chain.append_epoch({"kind": "TEST"})
        self.assertGreater(chain.seq, 0)
        self.assertEqual(len(writes), 1)

    def test_ack_lost_without_canonical_proof_does_not_replay(self):
        redis, _, chain = test_r9_core.ChainTests().fixture()
        original = redis.eval
        writes = []
        def execute(script, *args):
            if script.startswith("\n-- chain2 commit"):
                writes.append(script)
                raise RedisTimeout("response lost")
            return original(script, *args)
        redis.eval = execute
        with self.assertRaisesRegex(ChainFailure, "OUTCOME_UNKNOWN"):
            chain.append_epoch({"kind": "TEST"})
        self.assertEqual(chain.seq, 0)
        self.assertEqual(len(writes), 1)


class IngressBoundaries(unittest.TestCase):
    def pipeline(self, preflight):
        def check():
            self.assertFalse(pipeline._decision_lock._is_owned())
            preflight()
        @contextmanager
        def witness():
            check()
            yield
        pipeline = SimpleNamespace(_decision_lock=threading.RLock(), ingress_read=witness,
                                   on_bar=Mock(), on_trade=Mock(), on_status=Mock())
        recovery = SimpleNamespace(on_status=Mock(), on_stream_message=Mock())
        ingress = BoundedWSIngress(pipeline, recovery, lambda: True)
        ingress.accepting = True
        return pipeline, ingress

    def test_ingress_age_default_unchanged(self):
        _, ingress = self.pipeline(Mock())
        self.assertEqual(ingress.max_age, 5)

    def test_old_work_is_rejected_before_network_preflight(self):
        preflight = Mock()
        _, ingress = self.pipeline(preflight)
        with self.assertRaisesRegex(IngressBacklogError, "QUEUE_TOO_OLD"):
            ingress._work(("BAR", {"S": "X"}, None, time.monotonic()-6))
        preflight.assert_not_called()

    def test_closed_ingress_does_not_run_preflight(self):
        preflight = Mock()
        _, ingress = self.pipeline(preflight)
        ingress.accepting = False
        self.assertFalse(ingress._work(("BAR", {"S": "X"}, None, time.monotonic())))
        preflight.assert_not_called()

    def test_generation_preflight_failure_rejects_item(self):
        pipeline, ingress = self.pipeline(Mock(side_effect=NotLeader()))
        with self.assertRaises(NotLeader):
            ingress._work(("TRADE", {"S": "X"}, None, time.monotonic()))
        pipeline.on_trade.assert_not_called()


def ingress_case(kind):
    def test(self):
        preflight = Mock()
        pipeline, ingress = self.pipeline(preflight)
        getattr(pipeline, "on_" + kind.lower()).side_effect = (
            lambda *args: self.assertTrue(pipeline._decision_lock._is_owned()))
        self.assertTrue(ingress._work((kind, {"S": "X"}, None, time.monotonic())))
        preflight.assert_called_once()
        getattr(pipeline, "on_" + kind.lower()).assert_called_once()
    return test


for kind in ("BAR", "TRADE", "STATUS"):
    setattr(IngressBoundaries, "test_" + kind.lower() + "_preflight_outside_lock", ingress_case(kind))


class LeadershipWitness(unittest.TestCase):
    def bridge(self):
        bridge = OriginalBridge.__new__(OriginalBridge)
        bridge.leadership = SimpleNamespace(token=("owner", 1),
                                            require_current=Mock(return_value=("owner", 1)))
        bridge._ingress_local = threading.local()
        bridge.needs_revision = 0
        bridge.p = SimpleNamespace(_entry_opportunities={"X": True}, _active_by_symbol={},
                                   _entry_uncertain=set())
        return bridge

    def test_scoped_witness_does_not_refetch(self):
        bridge = self.bridge()
        with bridge.ingress_read():
            self.assertEqual(bridge.require_event_leadership(), ("owner", 1))
            self.assertEqual(bridge.require_event_leadership(), ("owner", 1))
        bridge.leadership.require_current.assert_called_once()

    def test_fresh_read_outside_scoped_witness(self):
        bridge = self.bridge()
        with bridge.ingress_read():
            pass
        bridge.require_event_leadership()
        self.assertEqual(bridge.leadership.require_current.call_count, 2)

    def test_witness_discarded_on_exception(self):
        bridge = self.bridge()
        with self.assertRaises(ValueError):
            with bridge.ingress_read():
                raise ValueError("local")
        self.assertFalse(hasattr(bridge._ingress_local, "token"))

    def test_local_snapshot_makes_no_network_call(self):
        bridge = self.bridge()
        needs = bridge.local_needs(bridge.leadership.token)
        self.assertEqual(needs.O, frozenset({"X"}))
        bridge.leadership.require_current.assert_not_called()

    def test_snapshot_rejects_missing_token(self):
        bridge = self.bridge()
        with self.assertRaises(NotLeader):
            bridge.local_needs(None)


def changed_witness(scope, replacement):
    def test(self):
        bridge = self.bridge()
        with bridge.ingress_read():
            bridge.leadership.token = replacement
            with self.assertRaises(NotLeader):
                if scope == "ingress":
                    bridge.require_event_leadership()
                else:
                    bridge.local_needs(("owner", 1))
    return test


for scope in ("ingress", "needs"):
    for scenario, replacement in (("lost", None), ("new_generation", ("owner", 2)),
                                  ("new_owner", ("other", 1))):
        setattr(LeadershipWitness, "test_" + scope + "_rejects_" + scenario,
                changed_witness(scope, replacement))
