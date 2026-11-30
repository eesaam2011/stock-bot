from decimal import Decimal
import unittest
import math
from datetime import datetime, timezone
from unittest.mock import patch

from ipr.display_levels import calculate_display_levels
from ipr.stop_width import passes_minimum_stop_width
from ipr import review_flags
from production_pipeline import ProductionDecisionPipeline
from active_trade_recovery import ActiveTradeChronologicalReconciler
from trade_monitor import MarketEvent, MonitorEvent, apply_event


class DisplayLevelTests(unittest.TestCase):
    def test_coya_uses_actual_displayed_r_for_both_halves(self):
        levels = calculate_display_levels("3.62", "3.582", "3.658", "3.696")
        self.assertTrue(levels.admissible)
        self.assertEqual((levels.stop, levels.entry, levels.buy_limit, levels.t1, levels.t2),
                         (358, 362, 363, 365, 369))
        self.assertEqual(levels.r_multiple(levels.t1), Decimal("0.75"))
        self.assertEqual(levels.split_exit_r(levels.entry), Decimal("0.375"))
        self.assertEqual(levels.split_exit_r(levels.t1), Decimal("0.75"))

    def test_quarter_risk_cap_blocks_kdk_and_aiot(self):
        for raw, entry in [
            (("1.2578", "1.24146", "1.27414", "1.29048"), 126),
            (("1.935", "1.92532", "1.94468", "1.95435"), 194),
        ]:
            with self.subTest(raw=raw):
                levels = calculate_display_levels(*raw)
                self.assertEqual((levels.risk, levels.buy_limit), (2, entry))
                self.assertFalse(levels.admissible)

    def test_equal_buy_limit_and_t1_is_blocked_even_with_four_cents_risk(self):
        levels = calculate_display_levels("1.20", "1.16", "1.21", "1.26")
        self.assertEqual(levels.risk, 4)
        self.assertEqual(levels.buy_limit, levels.t1)
        self.assertFalse(levels.admissible)

    def test_invalid_prices_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "INVALID_DISPLAY_PRICE"):
            calculate_display_levels("NaN", "1.16", "1.21", "1.26")

    def test_raw_stop_width_includes_one_percent_without_rounding(self):
        self.assertTrue(passes_minimum_stop_width("4.08", "4.0392"))
        self.assertFalse(passes_minimum_stop_width("4.08", "4.0397"))
        self.assertTrue(passes_minimum_stop_width("9.405", "9.26345"))

    def test_binary_float_noise_does_not_move_a_cent_or_one_percent_boundary(self):
        below = math.nextafter(1.18, 0)
        above = math.nextafter(1.18, 2)
        self.assertNotEqual(str(below), "1.18")
        self.assertNotEqual(str(above), "1.18")
        self.assertEqual(calculate_display_levels(1.25, below, 1.32, 1.40).stop, 118)
        self.assertEqual(calculate_display_levels(above, 1.10, 1.25, 1.30).buy_limit, 119)
        self.assertEqual(calculate_display_levels(1.10, 1.04, above, 1.30).t1, 118)
        self.assertTrue(passes_minimum_stop_width(30.0, (0.1 + 0.2) * 99))
        with patch("ipr.display_levels.normalized_price", lambda value: Decimal(str(value))):
            self.assertEqual(calculate_display_levels(1.25, below, 1.32, 1.40).stop, 117)
            self.assertEqual(calculate_display_levels(above, 1.10, 1.25, 1.30).buy_limit, 120)
        with patch("ipr.stop_width.normalized_price", lambda value: Decimal(str(value))):
            self.assertFalse(passes_minimum_stop_width(30.0, (0.1 + 0.2) * 99))

    def test_live_and_recovery_share_displayed_thresholds_and_legacy_fallback(self):
        now = datetime(2026, 11, 25, 19, tzinfo=timezone.utc)
        trade = dict(state="ACTIVE_PRE_T1", entry_alert_price=3.62, structural_stop=3.582,
                     t1=3.658, t2=3.696, monitoring_deadline="2026-11-25T20:00:00Z")
        displayed = dict(trade, display_levels_cents=vars(
            calculate_display_levels("3.62", "3.582", "3.658", "3.696")
        ))
        for state_of in (ProductionDecisionPipeline._state, ActiveTradeChronologicalReconciler._state):
            with patch.object(review_flags, "DISPLAY_CENT_RULE_ENABLED", True):
                state = state_of(None, displayed)
                self.assertEqual(apply_event(state, MarketEvent("TRADE", now, 0, 3.581))[1], MonitorEvent.NONE)
                self.assertEqual(apply_event(state, MarketEvent("TRADE", now, 0, 3.58))[1], MonitorEvent.STOP)
                self.assertEqual(apply_event(state, MarketEvent("TRADE", now, 0, 3.65))[1], MonitorEvent.T1)
                self.assertEqual(apply_event(state, MarketEvent("TRADE", now, 0, 3.69))[1], MonitorEvent.T2)
                self.assertEqual(state_of(None, trade).stop, 3.582)
            with patch.object(review_flags, "DISPLAY_CENT_RULE_ENABLED", False):
                self.assertEqual(state_of(None, displayed).stop, 3.582)
