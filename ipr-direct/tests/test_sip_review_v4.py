"""Documented-print replay using the V3 decision, recovery and renderer code."""
import json
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from active_trade_recovery import ActiveTradeChronologicalReconciler, parse_ts
from constants import ENTRY_PRICE_WAIT_SECONDS, MONITORING_HORIZON_SECONDS
from entry_engine import SIPTrade, evaluate_entry_price
from ipr.display_levels import calculate_display_levels
from ipr.price_policy import trade_price_allowed
from ipr.sender import managed_messages, text
from ipr.stop_width import passes_minimum_stop_width
from state_store import base_record
from test_managed_trade_event import AtomicStore

CASES = json.loads(Path(__file__).with_name("fixtures").joinpath("sip_review_v4.json").read_text())
SYMBOLS = ("WRN", "RSKD", "WFF", "ADRX", "COYA", "AIOT", "KULR")
ELIGIBLE_SELECTED = {"COYA", "KULR"}
FINAL_FLAGS = {
    "SIP_ELIGIBLE_PRICE_ONLY_ENABLED": True,
    "SIP_MONITOR_MISSING_METADATA_ELIGIBLE_ENABLED": False,
    "DISPLAY_CENT_RULE_ENABLED": True,
    "MINIMUM_STOP_WIDTH_FILTER_ENABLED": True,
    "MANAGED_POSITION_NOTIFY_EACH_LEVEL_ENABLED": False,
}


def replay(symbol, scope):
    case = CASES[symbol]
    selected = case["selected"]
    rows = case[scope]
    entry, stop, t1, t2 = case["levels"]
    levels = calculate_display_levels(entry, stop, t1, t2)
    width = passes_minimum_stop_width(entry, stop)
    selected_eligible = trade_price_allowed(selected)
    entry_time = parse_ts(selected["received_at"])
    trigger = parse_ts(case["trigger"]) if case["trigger"] not in (None, "UNKNOWN") else None
    decision = None
    modeled = None
    if trigger is not None:
        decision = evaluate_entry_price(trigger, entry_time, [
            SIPTrade(selected["p"], parse_ts(selected["t"]), entry_time,
                     selected["seq"], selected_eligible),
        ], False)
        if scope == "full":
            # REST has market timestamps, but not the historical live receipt times.
            # Report the first print on a zero-latency market clock separately.
            deadline = trigger + timedelta(seconds=ENTRY_PRICE_WAIT_SECONDS)
            for row in rows:
                at = parse_ts(row["t"])
                if not trigger <= at <= deadline or not trade_price_allowed(row):
                    continue
                modeled = evaluate_entry_price(trigger, at, [
                    SIPTrade(row["p"], at, at, 0, trade_price_allowed(row)),
                ], False)
                break
    report = {
        "selected_trade_eligible": selected_eligible,
        "recorded_trade_entry_engine": decision.status.value if decision else "UNKNOWN",
        "recorded_trade_price_ready": decision.entry_alert_price if decision and decision.entry_alert_price is not None else "UNKNOWN",
        "first_eligible_zero_latency_price": modeled.entry_alert_price if modeled else "UNKNOWN",
        "first_eligible_zero_latency_time": modeled.trade_ts.isoformat() if modeled else "UNKNOWN",
        "raw_levels": case["levels"], "displayed_levels_cents": vars(levels),
        "cents_admissible_at_original_price": levels.admissible,
        "width_pass_at_original_price": width,
        "prints": len(rows), "eligible_prints": sum(map(trade_price_allowed, rows)),
        "entry_message": "UNKNOWN", "followup_messages": [], "stages": [],
        "new_terminal_r": "UNKNOWN", "historical_new_outcome": "UNKNOWN",
    }
    if not levels.admissible or not width:
        report["conditional_followup"] = "Original levels fail configured admission gates"
        return report

    # Seed only the recorded levels. A rejected original entry remains rejected.
    # This independent follow-up probe isolates the handling of documented prints.
    report["conditional_followup"] = "Seeded historical levels; entry not reconstructed from bars"
    last = max(parse_ts(row["t"]) for row in rows)
    deadline = entry_time + timedelta(seconds=MONITORING_HORIZON_SECONDS)
    covered_end = case["full_window_end"] if scope == "full" else None
    if covered_end and parse_ts(covered_end) >= deadline:
        last = deadline
    rec = base_record("trade", entry_time.date().isoformat(), symbol, "ACTIVE_PRE_T1", entry_time.isoformat())
    rec.update(trade_id=f"sip-v4-{symbol}", entry_alert_price=float(entry),
               structure_low=float(stop), structural_stop=float(stop),
               risk_pct=(float(entry)-float(stop))/float(entry)*100, t1=float(t1), t2=float(t2),
               monitoring_deadline=deadline.isoformat(), leader_generation=1, worker_instance_id="fixture",
               display_levels_cents=vars(levels))
    if decision and decision.entry_alert_price == float(entry):
        report["entry_message"] = text({"event_type":"ENTRY","symbol":symbol}, rec)
    source = SimpleNamespace(
        trades=lambda _, start, end: [r for r in rows if start <= parse_ts(r["t"]) <= end],
        native_1m_gap=lambda *_: [],
    )
    store = AtomicStore(rec)
    store.generation_key = "generation"
    runner = ActiveTradeChronologicalReconciler(source, store, "fixture", now_fn=lambda: last)
    runner.lua = store
    recovered = runner.reconcile(rec)
    report["seeded_state"] = recovered["state"]
    for data in store.rows.values():
        event = json.loads(data)
        if event.get("event_type") is None:
            continue
        report["stages"].extend(event["payload"]["managed_stages"])
        report["followup_messages"].extend(msg for _,_,msg in managed_messages(event))
    for stage in report["stages"]:
        if stage["kind"] in ("STOP","POST_T1_EXIT"):
            report["new_terminal_r"] = stage["result_r"]
    return report


class DocumentedSIPReplay(unittest.TestCase):
    def assert_case(self, symbol):
        with patch.multiple("ipr.review_flags", **FINAL_FLAGS):
            for scope in ("archive", "full"):
                with self.subTest(symbol=symbol, scope=scope):
                    result = replay(symbol, scope)
                    self.assertEqual(result["selected_trade_eligible"], symbol in ELIGIBLE_SELECTED)
                    self.assertGreater(result["prints"], 0)
                    self.assertEqual(result["cents_admissible_at_original_price"], symbol in ("RSKD", "ADRX", "COYA"))
                    if symbol == "COYA":
                        self.assertEqual(result["recorded_trade_price_ready"], 3.62)
                        self.assertIn("3.62", result["entry_message"])
                        kinds = [stage["kind"] for stage in result["stages"]]
                        self.assertTrue(kinds)
                        if scope == "archive":
                            self.assertEqual(kinds[:2], ["T1", "T2"])
                            self.assertEqual(result["stages"][0]["trade_price"], 3.7)
                        else:
                            self.assertEqual(kinds, ["T1", "T2", "FINAL"])
                            self.assertEqual(result["seeded_state"], "MONITORING_EXPIRED")
                            self.assertIn("بع الباقي", result["followup_messages"][-1])
                    elif symbol == "RSKD":
                        self.assertEqual(result["recorded_trade_price_ready"], "UNKNOWN")
                        self.assertEqual([stage["kind"] for stage in result["stages"]],
                                         [] if scope == "archive" else ["T1", "FINAL"])
                    elif symbol != "KULR":
                        self.assertEqual(result["recorded_trade_price_ready"], "UNKNOWN")

    def test_wrn(self): self.assert_case("WRN")
    def test_rskd(self): self.assert_case("RSKD")
    def test_wff(self): self.assert_case("WFF")
    def test_adrx(self): self.assert_case("ADRX")
    def test_coya(self): self.assert_case("COYA")
    def test_aiot(self): self.assert_case("AIOT")
    def test_kulr(self): self.assert_case("KULR")


if __name__ == "__main__":
    with patch.multiple("ipr.review_flags", **FINAL_FLAGS):
        print(json.dumps({s:{scope:replay(s,scope) for scope in ("archive","full")}
                          for s in SYMBOLS}, ensure_ascii=False, indent=2))
