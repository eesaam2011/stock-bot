import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ipr import review_flags
from entry_engine import EntryStatus
from risk_engine import RiskDecision, RiskStatus
from production_pipeline import ProductionDecisionPipeline


class DisplayAdmissionTests(unittest.TestCase):
    def test_cents_guard_precedes_trade_builder_and_is_independently_switchable(self):
        now = datetime(2026, 11, 25, 19, 41, tzinfo=timezone.utc)
        opportunity = {"state": "CONFLUENCE_VALID", "entry_trigger_ts": now.isoformat()}
        pipeline = SimpleNamespace(
            utc_now=lambda: now, session="2026-11-25",
            _entry_opportunities={"KDK": opportunity}, _entry_uncertain=set(),
            signal_gate=SimpleNamespace(window_reason=lambda _: None, pair_reason=lambda *args: None),
            trades={}, halted=set(), bars={}, _get=lambda *args: {"decision_available_ts": now.isoformat()},
            _entry_exit=Mock(), _terminal_opportunity=Mock(), leadership=object(),
            lua=Mock(), _active_by_symbol={},
        )
        decision = SimpleNamespace(status=EntryStatus.PRICE_READY, entry_alert_price=1.2578)
        risk = RiskDecision(RiskStatus.APPROVED, 1.25, 1.24146, 1.3, 1.27414, 1.29048)
        with patch("production_pipeline.evaluate_entry_price", return_value=decision), \
             patch("production_pipeline.evaluate_structural_risk", return_value=risk), \
             patch("production_pipeline.EntryCommitBuilder", side_effect=RuntimeError("BUILDER_REACHED")) as builder:
            with patch.object(review_flags, "DISPLAY_CENT_RULE_ENABLED", True):
                ProductionDecisionPipeline._try_entry_checked(pipeline, "KDK", now)
            builder.assert_not_called()
            pipeline.lua.atomic_entry.assert_not_called()
            self.assertEqual(pipeline._active_by_symbol, {})
            pipeline._terminal_opportunity.assert_called_once_with(
                "KDK", opportunity, now, "ENTRY_REJECTED", "ENTRY_REJECTED_DISPLAY_CENT_RULE",
            )
            with patch.object(review_flags, "DISPLAY_CENT_RULE_ENABLED", False):
                with self.assertRaisesRegex(RuntimeError, "BUILDER_REACHED"):
                    ProductionDecisionPipeline._try_entry_checked(pipeline, "KDK", now)

    def test_width_filter_suppresses_outbox_and_records_study(self):
        now = datetime(2026, 11, 25, 19, 41, tzinfo=timezone.utc)
        opportunity = {"state": "CONFLUENCE_VALID", "entry_trigger_ts": now.isoformat(),
                       "event_id": "test-opportunity"}
        pipeline = SimpleNamespace(
            utc_now=lambda: now, session="2026-11-25",
            _entry_opportunities={"X": opportunity}, _entry_uncertain=set(),
            signal_gate=SimpleNamespace(window_reason=lambda _: None, pair_reason=lambda *args: None),
            trades={}, halted=set(), bars={}, _get=lambda *args: {"decision_available_ts": now.isoformat()},
            _entry_exit=Mock(), _terminal_opportunity=Mock(), leadership=object(),
            lua=Mock(), _active_by_symbol={}, _observe_filtered_positions=Mock(),
        )
        decision = SimpleNamespace(status=EntryStatus.PRICE_READY, entry_alert_price=10.0)
        risk = RiskDecision(RiskStatus.APPROVED, 9.95, 9.95, 0.5, 10.05, 10.1)
        with patch("production_pipeline.evaluate_entry_price", return_value=decision),              patch("production_pipeline.evaluate_structural_risk", return_value=risk),              patch("production_pipeline.EntryCommitBuilder", side_effect=RuntimeError("BUILDER_REACHED")) as builder,              patch.object(review_flags, "DISPLAY_CENT_RULE_ENABLED", True):
            with patch.object(review_flags, "MINIMUM_STOP_WIDTH_FILTER_ENABLED", True):
                ProductionDecisionPipeline._try_entry_checked(pipeline, "X", now)
            builder.assert_not_called()
            pipeline.lua.atomic_entry.assert_not_called()
            self.assertEqual(pipeline._active_by_symbol, {})
            pipeline._terminal_opportunity.assert_called_once_with(
                "X", opportunity, now, "ENTRY_REJECTED", "ENTRY_FILTERED_STOP_WIDTH",
            )
            self.assertEqual(pipeline._observe_filtered_positions.call_args.args[:4],
                             ("add", "X", "test-opportunity", now))
            with patch.object(review_flags, "MINIMUM_STOP_WIDTH_FILTER_ENABLED", False):
                with self.assertRaisesRegex(RuntimeError, "BUILDER_REACHED"):
                    ProductionDecisionPipeline._try_entry_checked(pipeline, "X", now)
