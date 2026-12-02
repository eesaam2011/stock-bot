import asyncio
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from contention_probe import ObservedRLock, Probe
from ipr.recovery_diag import Recorder
from ws_ingress import BoundedWSIngress, IngressBacklogError


class IngressQueueDiagnostics(unittest.IsolatedAsyncioTestCase):
    def fixture(self, diagnostic):
        calls = []
        lock = ObservedRLock(Probe("fixture"))
        lock.observe_waiters = diagnostic is not None
        pipeline = SimpleNamespace(
            _decision_lock=lock, _entry_opportunities={"X": True},
            _active_by_symbol={}, on_bar=lambda *a: calls.append(("BAR", a[-1])),
            on_trade=lambda *a: calls.append(("TRADE", a[-1])),
            on_status=lambda *a: calls.append("STATUS"),
        )
        recovery = SimpleNamespace(on_status=lambda *a: calls.append("recovery_status"),
                                   on_stream_message=lambda kind, msg: calls.append(kind))
        ingress = BoundedWSIngress(
            pipeline, recovery, lambda: False, ingress_diagnostics=diagnostic,
            logger=lambda *args, **kwargs: None, on_gap=lambda: calls.append("gap"),
        )
        return ingress, lock, calls

    async def test_processing_and_failure_equivalence_with_broken_sink(self):
        def broken(*args):
            raise RuntimeError("observer failure")

        outcomes = []
        for diagnostic in (None, broken):
            ingress, _, calls = self.fixture(diagnostic)
            await ingress.begin()
            try:
                for kind in ("BAR", "TRADE", "STATUS"):
                    ingress.submit(kind, {"S": "X"}, None)
                await asyncio.wait_for(ingress.q.join(), 2)
                ingress.inflight = ("BAR", {"S": "X"}, None, time.monotonic() - 6)
                failure = await asyncio.wait_for(ingress.wait_failure(), 2)
                outcomes.append((calls, str(failure), ingress.accepting, ingress.failure_count,
                                 dict(ingress.processed), dict(ingress.dropped)))
            finally:
                ingress.inflight = None
                await ingress.end()
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(outcomes[1][1:4], ("INGRESS_BACKLOG_TIMEOUT", False, 1))

    async def test_waiter_owner_worker_stacks_and_queue_distribution(self):
        captured = []
        ingress, lock, _ = self.fixture(lambda row, stacks: captured.append((row, stacks)))
        await ingress.begin()
        released = threading.Event()
        hold_started = threading.Event()

        def hold_lock():
            with lock.operation("poll_native5"), lock:
                hold_started.set()
                released.wait(4)

        owner = threading.Thread(target=hold_lock)
        owner.start()
        try:
            self.assertTrue(await asyncio.to_thread(hold_started.wait, 2))
            ingress.q.put_nowait(("BAR", {"S": "X"}, None, time.monotonic() - 2.1))
            ingress.submit("TRADE", {"S": "X"}, None)
            ingress.submit("STATUS", {"S": "X"}, None)
            for _ in range(100):
                if captured:
                    break
                await asyncio.sleep(.01)
            self.assertEqual(len(captured), 1)
            row, stacks = captured[0]
            self.assertEqual(row["trigger"], "QUEUE_AGE_OVER_2_SECONDS")
            self.assertEqual(row["queue_by_kind"], {"BAR": 0, "TRADE": 1, "STATUS": 1})
            self.assertEqual((row["worker"]["kind"], row["worker"]["symbol"]), ("BAR", "X"))
            self.assertEqual(row["decision_lock_owner"]["operation"], "poll_native5")
            self.assertEqual(row["decision_lock_owner"]["thread_id"], owner.ident)
            self.assertEqual(row["decision_lock_waiters"][0]["operation"], "ingress_BAR")
            self.assertEqual(set(stacks), {"worker", "owner"})
        finally:
            released.set()
            await asyncio.to_thread(owner.join, 2)
            await ingress.end()

    async def test_too_old_captures_working_thread_and_emits_once(self):
        captured = []
        ingress, _, calls = self.fixture(lambda row, stacks: captured.append((row, stacks)))
        ingress.q = asyncio.Queue()
        ingress.failure = asyncio.get_running_loop().create_future()
        ingress.accepting = True
        records = await asyncio.to_thread(
            ingress._work_batch, [("BAR", {"S": "X"}, None, time.monotonic() - 6)],
        )
        error = records[0][2]
        self.assertIsInstance(error, IngressBacklogError)
        ingress._fail(error)
        self.assertEqual(calls, ["gap"])
        self.assertEqual(len(captured), 1)
        row, stacks = captured[0]
        self.assertEqual(row["reason"], "INGRESS_QUEUE_TOO_OLD")
        self.assertEqual(row["worker"]["thread_id"], row["decision_lock_owner"]["thread_id"])
        self.assertEqual(set(stacks), {"worker"})
        self.assertGreater(row["trigger_item_age_seconds"], 5)

    async def test_recorder_queues_without_recovery_window_or_inline_io(self):
        runtime = SimpleNamespace(boot_number=1, a=SimpleNamespace(
            bridge=SimpleNamespace(p=SimpleNamespace(session="fixture"))))
        output = []
        recorder = Recorder(runtime, sink=output.append)
        with patch("ipr.recovery_diag.enabled", return_value=True):
            recorder.ingress_snapshot(
                {"trigger": "FAILURE", "reason": "INGRESS_QUEUE_TOO_OLD", "capture_monotonic": 1},
                {"worker": (7, [("ws_ingress.py", 42, "_work")])},
            )
            self.assertEqual(output, [])
            recorder.drain()
        self.assertTrue(any("R1010_DIAG_INGRESS_QUEUE" in line for line in output))
        self.assertTrue(any("R1010_DIAG_INGRESS_STACK" in line for line in output))
