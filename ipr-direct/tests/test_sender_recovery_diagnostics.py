import asyncio
from datetime import datetime, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ipr.redis_read_recovery import RedisReadExpired, RedisReadRecovery, RedisReadTimeout


class SenderRecoveryDiagnostics(unittest.TestCase):
    def setUp(self):
        self.runtime = SimpleNamespace(a=SimpleNamespace(transport_trusted=False),
                                       revoke=Mock())
        self.recovery = RedisReadRecovery(self.runtime)
        self.output = self.enterContext(patch("ipr.redis_read_recovery.print", create=True))
        self.timer = self.enterContext(patch("ipr.redis_read_recovery.time"))
        self.timer.monotonic.return_value = 10.0
        self.utc = datetime(2026, 12, 4, 1, 2, 3, tzinfo=timezone.utc)
        wall = self.enterContext(patch("ipr.redis_read_recovery.datetime"))
        wall.now.return_value = self.utc

    def rows(self):
        for call in self.output.call_args_list:
            self.assertEqual(call.kwargs, {"flush": True})
        return [json.loads(call.args[0]) for call in self.output.call_args_list]

    def resume(self, at=12.345):
        self.timer.monotonic.return_value = at
        self.runtime.a.transport_trusted = True
        self.recovery.scan_succeeded()

    def test_timeout_logs_once_and_preserves_existing_effects(self):
        error = RedisReadTimeout("GET sensitive argument must not be logged")
        self.recovery.note_timeout(error)
        self.recovery.note_timeout(error)
        self.assertEqual(self.rows(), [{"stage": "REDIS_SENDER_SUSPENDED",
                                       "reason": "REDIS_READ_TIMEOUT", "utc": self.utc.isoformat()}])
        self.assertIs(self.recovery.pending, error)
        self.assertTrue(self.recovery.suspended)
        self.assertTrue(self.recovery.barrier.paused)
        self.assertFalse(self.recovery.ready.is_set())
        self.runtime.revoke.assert_called_once_with("REDIS_READ_TIMEOUT")

    def test_expired_read_uses_fixed_reason(self):
        self.recovery.note_timeout(RedisReadExpired("private details"))
        self.assertEqual(self.rows()[0]["reason"], "REDIS_READ_EXPIRED")
        self.assertNotIn("private", self.output.call_args.args[0])

    def test_ambiguous_logs_once_without_changing_repeated_revocation(self):
        self.recovery.note_ambiguous()
        self.recovery.note_ambiguous()
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]["reason"], "REDIS_WRITE_OUTCOME_UNKNOWN")
        self.assertTrue(self.recovery.ambiguous)
        self.assertEqual(self.runtime.revoke.call_count, 2)

    def test_timeout_then_ambiguous_keeps_first_timestamp_and_reason(self):
        self.recovery.note_timeout(RedisReadTimeout("MGET"))
        self.timer.monotonic.return_value = 20.0
        self.recovery.note_ambiguous()
        self.resume(25.0)
        self.assertEqual([r["stage"] for r in self.rows()],
                         ["REDIS_SENDER_SUSPENDED", "REDIS_SENDER_RESUMED"])
        self.assertEqual(self.rows()[0]["reason"], "REDIS_READ_TIMEOUT")
        self.assertEqual(self.rows()[1]["suspended_seconds"], 15.0)

    def test_ambiguous_then_timeout_does_not_log_another_transition(self):
        self.recovery.note_ambiguous()
        self.recovery.note_timeout(RedisReadTimeout("GET"))
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]["reason"], "REDIS_WRITE_OUTCOME_UNKNOWN")

    def test_resume_once_with_rounded_monotonic_duration_and_utc(self):
        self.recovery.note_timeout(RedisReadTimeout("GET"))
        self.resume(12.346)
        self.recovery.scan_succeeded()
        self.assertEqual(self.rows()[1], {"stage": "REDIS_SENDER_RESUMED",
                                        "suspended_seconds": 2.35, "utc": self.utc.isoformat()})
        self.assertEqual(len(self.rows()), 2)
        self.assertFalse(self.recovery.suspended)
        self.assertIsNone(self.recovery._sender_suspended_at)

    def test_scan_before_any_suspension_logs_nothing(self):
        self.recovery.scan_succeeded()
        self.recovery.scan_succeeded()
        self.output.assert_not_called()
        self.assertFalse(self.recovery.suspended)

    def test_untrusted_scan_cannot_resume_or_log_resume(self):
        self.recovery.note_timeout(RedisReadTimeout("GET"))
        self.recovery.scan_succeeded()
        self.assertTrue(self.recovery.suspended)
        self.assertEqual(len(self.rows()), 1)

    def test_active_recovery_cannot_resume_or_log_new_timeout(self):
        self.recovery.note_timeout(RedisReadTimeout("GET"))
        self.recovery.active = True
        self.runtime.a.transport_trusted = True
        self.recovery.note_timeout(RedisReadTimeout("MGET"))
        self.recovery.scan_succeeded()
        self.assertTrue(self.recovery.suspended)
        self.assertEqual(len(self.rows()), 1)

    def test_each_new_suspension_gets_its_own_duration(self):
        self.recovery.note_timeout(RedisReadTimeout("GET"))
        self.resume(14.0)
        self.recovery.pending = None
        self.timer.monotonic.return_value = 30.0
        self.recovery.note_timeout(RedisReadExpired("expired"))
        self.resume(30.004)
        self.assertEqual([r.get("suspended_seconds") for r in self.rows()],
                         [None, 4.0, None, 0.0])
        self.assertEqual(self.rows()[2]["reason"], "REDIS_READ_EXPIRED")

    def test_suspend_print_failure_does_not_change_recovery(self):
        self.output.side_effect = OSError("closed output")
        self.recovery.note_timeout(RedisReadTimeout("GET"))
        self.recovery.note_timeout(RedisReadTimeout("GET"))
        self.assertEqual(self.output.call_count, 1)
        self.assertTrue(self.recovery.suspended)
        self.assertFalse(self.recovery.ready.is_set())
        self.output.reset_mock(side_effect=True)
        self.resume(13.0)
        self.assertEqual(self.rows()[0]["suspended_seconds"], 3.0)

    def test_resume_print_failure_does_not_repeat_or_keep_suspended(self):
        self.recovery.note_ambiguous()
        self.output.side_effect = OSError("closed output")
        self.resume()
        self.recovery.scan_succeeded()
        self.assertFalse(self.recovery.suspended)
        self.assertEqual(self.output.call_count, 2)

    def test_serialization_failure_is_diagnostic_only(self):
        with patch("ipr.redis_read_recovery.json.dumps", side_effect=ValueError("fixture")):
            self.recovery.note_ambiguous()
        self.assertTrue(self.recovery.suspended)
        self.assertTrue(self.recovery.ambiguous)
        self.output.assert_not_called()

    def test_diagnostic_clock_failure_cannot_prevent_state_transitions(self):
        self.timer.monotonic.side_effect = RuntimeError("fixture")
        self.recovery.note_timeout(RedisReadTimeout("GET"))
        self.resume()
        self.assertFalse(self.recovery.suspended)
        self.output.assert_not_called()


class DirectRecoveryDiagnostics(unittest.IsolatedAsyncioTestCase):
    async def test_direct_recovery_logs_once_and_waits_for_scan_to_resume(self):
        runtime = SimpleNamespace(a=SimpleNamespace(transport_trusted=False),
                                  revoke=Mock(), ws=None, stop=asyncio.Event(),
                                  clock=lambda: 0, check_session=Mock(),
                                  leader=SimpleNamespace(require_current=Mock()))
        recovery = RedisReadRecovery(runtime)
        with patch("ipr.redis_read_recovery.print", create=True) as output, \
                patch("ipr.redis_read_recovery.time") as timer:
            timer.monotonic.return_value = 20.0
            await recovery.recover()
            self.assertTrue(recovery.suspended)
            self.assertFalse(recovery.active)
            self.assertTrue(recovery.ready.is_set())
            await recovery.recover()
            self.assertEqual(output.call_count, 1)
            runtime.a.transport_trusted = True
            timer.monotonic.return_value = 23.456
            recovery.scan_succeeded()
            recovery.scan_succeeded()
            self.assertEqual(output.call_count, 2)
            self.assertEqual(json.loads(output.call_args.args[0])["suspended_seconds"], 3.46)
