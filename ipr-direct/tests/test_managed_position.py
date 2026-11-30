import unittest
from datetime import datetime, timedelta, timezone

from ipr.display_levels import calculate_display_levels
from ipr.managed_position import ManagedPosition, expire, observe_trade


class ManagedPositionTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 25, 19, tzinfo=timezone.utc)
        levels = calculate_display_levels("3.62", "3.582", "3.658", "3.696")
        self.position = ManagedPosition(levels, self.now + timedelta(hours=2))

    def test_t1_then_break_even(self):
        position, alerts = observe_trade(self.position, self.now, "3.65", eligible=True)
        self.assertEqual((alerts[0].kind, position.stop_cents), ("T1", 362))
        position, alerts = observe_trade(position, self.now, "3.62", eligible=True)
        self.assertTrue(position.closed)
        self.assertEqual((alerts[0].kind, alerts[0].result_r), ("POST_T1_EXIT", "0.375"))

    def test_gap_over_targets_and_trailing_steps(self):
        position, alerts = observe_trade(self.position, self.now, "3.73", eligible=True)
        self.assertEqual([(a.kind, a.stop_cents) for a in alerts],
                         [("T1", 362), ("T2", 365), ("TRAIL", 369)])
        position, alerts = observe_trade(position, self.now, "3.77", eligible=True)
        self.assertEqual((alerts[0].kind, position.stop_cents), ("TRAIL", 373))
        position, alerts = observe_trade(position, self.now, "3.73", eligible=True)
        self.assertTrue(position.closed)
        self.assertEqual((alerts[0].kind, alerts[0].result_r), ("STOP", "1.75"))

    def test_timer_uses_last_eligible_print_and_is_idempotent(self):
        position, _ = observe_trade(self.position, self.now, "3.63", eligible=True)
        position, _ = observe_trade(position, self.now, "3.90", eligible=False, stop_only=True)
        position, alerts = expire(position, position.deadline)
        self.assertEqual((alerts[0].kind, alerts[0].last_price, alerts[0].last_price_age_seconds),
                         ("FINAL", "3.630000", 7200))
        self.assertEqual(expire(position, position.deadline)[1], ())

    def test_gap_notification_flag_preserves_stage_order(self):
        from unittest.mock import patch

        from ipr.managed_position import gap_message, notifications

        _, alerts = observe_trade(self.position, self.now, "3.77", eligible=True)
        flag = "ipr.review_flags.MANAGED_POSITION_NOTIFY_EACH_LEVEL_ENABLED"
        with patch(flag, False):
            grouped, = notifications(alerts)
        with patch(flag, True):
            separate = notifications(alerts)
        self.assertEqual([a["kind"] for a in grouped["stages"]], ["T1", "T2", "TRAIL", "TRAIL"])
        message = gap_message("COYA", grouped)
        self.assertIn("تحقق T1 وT2", message)
        self.assertIn("بع النصف الأول عند T1 (3.65)", message)
        self.assertIn("الوقف الجديد للباقي: 3.73", message)
        self.assertEqual(grouped["alert"]["stop_cents"], 373)
        self.assertEqual([n["alert"] for n in separate], grouped["stages"])

    def test_position_round_trip_retains_moved_stop(self):
        from ipr.managed_position import position_from_record, position_record

        moved, _ = observe_trade(self.position, self.now, "3.77", eligible=True)
        restored = position_from_record({
            "state": "ACTIVE_POST_T1",
            "display_levels_cents": vars(moved.levels),
            "managed_position": position_record(moved),
        }, deadline=moved.deadline)
        self.assertEqual(restored, moved)
        closed, alerts = observe_trade(restored, self.now, "3.73", eligible=True)
        self.assertTrue(closed.closed)
        self.assertEqual(alerts[0].result_r, "1.75")


    def test_preexisting_displayed_post_t1_restores_break_even_stop(self):
        from ipr.managed_position import position_from_record

        position = position_from_record({
            "state": "ACTIVE_POST_T1",
            "display_levels_cents": vars(self.position.levels),
        }, deadline=self.position.deadline)
        closed, alerts = observe_trade(position, self.now, "3.62", eligible=True)
        self.assertTrue(closed.closed)
        self.assertEqual((alerts[0].kind, alerts[0].result_r), ("POST_T1_EXIT", "0.375"))
