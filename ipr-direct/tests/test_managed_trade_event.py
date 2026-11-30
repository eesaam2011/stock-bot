import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from event_ids import trade_event_id
from redis_lua_production import AtomicConflict
from state_store import base_record, canonical_json, key_outbox, key_trade
from ipr.display_levels import calculate_display_levels
from ipr.managed_position import observe_trade, position_from_record
from ipr.managed_trade_event import commit, enabled
from ipr.sender import managed_messages


class AtomicStore:
    def __init__(self, record):
        self.rows = {key_trade(record["trade_id"]): canonical_json(record)}
        self.writes = 0

    def get(self, key):
        return self.rows.get(key)

    def atomic_trade_event(self, worker, trade_key, expected, new, event_key, event):
        if self.rows[trade_key] != expected:
            raise AtomicConflict()
        self.rows.update({trade_key: new, event_key: event})
        self.writes += 1


class ManagedTradeEventTests(unittest.TestCase):
    def setUp(self):
        self.at = datetime(2026, 11, 25, 19, tzinfo=timezone.utc)
        self.deadline = self.at + timedelta(hours=2)
        self.record = base_record("trade", "session", "COYA", "ACTIVE_PRE_T1", self.at.isoformat())
        self.record.update(
            trade_id="trade", entry_alert_price=3.62, structure_low=3.58,
            structural_stop=3.582, risk_pct=1.05, t1=3.658, t2=3.696,
            monitoring_deadline=self.deadline.isoformat(), leader_generation=1,
            worker_instance_id="worker",
            display_levels_cents=vars(calculate_display_levels(3.62, 3.582, 3.658, 3.696)),
        )

    def test_atomic_record_survives_restart_before_delivery_and_retry(self):
        for per_level in (False, True):
            with self.subTest(per_level=per_level), patch(
                "ipr.review_flags.MANAGED_POSITION_NOTIFY_EACH_LEVEL_ENABLED", per_level
            ):
                store = AtomicStore(self.record)
                position = position_from_record(self.record, deadline=self.deadline)
                position, alerts = observe_trade(position, self.at, 3.77, eligible=True)
                args = (store, store, "worker", 1, self.record, position, alerts, self.at, 3.77)
                saved = commit(*args)
                self.assertEqual(saved, commit(*args))
                self.assertEqual(store.writes, 1)
                event = json.loads(store.get(key_outbox(saved["managed_event_id"])))
                self.assertEqual([row["kind"] for row in event["payload"]["managed_stages"]],
                                 ["T1", "T2", "TRAIL", "TRAIL"])
                messages = managed_messages(event)
                self.assertEqual(len(messages), 4 if per_level else 1)
                self.assertEqual(len({identity for identity, _, _ in messages}), len(messages))

    def test_trailing_identity_is_stable_but_differs_by_level(self):
        self.assertEqual(trade_event_id("TRAIL", "trade", 373), trade_event_id("TRAIL", "trade", 373))
        self.assertNotEqual(trade_event_id("TRAIL", "trade", 373), trade_event_id("TRAIL", "trade", 377))

    def test_legacy_record_without_display_levels_is_not_managed(self):
        del self.record["display_levels_cents"]
        with patch("ipr.review_flags.DISPLAY_CENT_RULE_ENABLED", True):
            self.assertFalse(enabled(self.record))

    def test_recovery_after_saved_t2_keeps_the_raised_stop(self):
        from active_trade_recovery import ActiveTradeChronologicalReconciler

        store = AtomicStore(self.record)
        position = position_from_record(self.record, deadline=self.deadline)
        position, alerts = observe_trade(position, self.at, 3.69, eligible=True)
        saved = commit(store, store, "worker", 1, self.record, position, alerts, self.at, 3.69)
        later = self.at + timedelta(seconds=1)
        from trade_monitor import MarketEvent

        replay = ActiveTradeChronologicalReconciler(None, store, "worker", now_fn=lambda: later)
        replay._events = lambda *args: [
            MarketEvent("TRADE", self.at, 0, 3.69),
            MarketEvent("TRADE", later, 1, 3.65),
        ]
        store.generation_key = "generation"
        replay.lua = store
        with patch("ipr.review_flags.DISPLAY_CENT_RULE_ENABLED", True):
            result = replay.reconcile(saved)
        self.assertEqual(result["state"], "CLOSED_STOP")
        self.assertEqual(store.writes, 2)
        event = json.loads(store.get(key_outbox(result["trade"]["managed_event_id"])))
        stage, = event["payload"]["managed_stages"]
        self.assertEqual((stage["kind"], stage["stop_cents"], stage["result_r"]),
                         ("STOP", 365, "0.75"))

    def test_live_timer_closes_without_a_new_print(self):
        from types import SimpleNamespace
        from entry_engine import SIPTrade
        from production_pipeline import ProductionDecisionPipeline

        pipeline = ProductionDecisionPipeline.__new__(ProductionDecisionPipeline)
        store = AtomicStore(self.record)
        pipeline.r = pipeline.lua = store
        pipeline.worker_id = "worker"
        pipeline.leadership = SimpleNamespace(
            require_current=lambda: SimpleNamespace(leader_generation=1),
        )
        pipeline._active_by_symbol = {"COYA": self.record}
        with patch("ipr.review_flags.DISPLAY_CENT_RULE_ENABLED", True):
            pipeline._monitor_trade("COYA", SIPTrade(3.63, self.at, self.at))
            pipeline.expire_managed_positions.__wrapped__(pipeline, self.deadline)
            pipeline.expire_managed_positions.__wrapped__(pipeline, self.deadline)
        self.assertEqual(store.writes, 1)
        saved = json.loads(store.get(key_trade("trade")))
        self.assertEqual(saved["state"], "MONITORING_EXPIRED")
        event = json.loads(store.get(key_outbox(saved["managed_event_id"])))
        stage, = event["payload"]["managed_stages"]
        self.assertEqual((stage["last_price"], stage["last_price_age_seconds"]),
                         ("3.630000", 7200))

    def test_maintenance_does_not_queue_or_mutate_during_recovery(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from r4b.recovery_io import Coordinator

        pipeline = SimpleNamespace(expire_entry_opportunities=Mock(), expire_managed_positions=Mock())
        adapter = SimpleNamespace(bridge=SimpleNamespace(p=pipeline), measure=SimpleNamespace(),
                                  transport_trusted=True)
        coordinator = Coordinator(adapter)
        coordinator.begin()
        coordinator.expire_managed_positions(self.deadline)
        self.assertEqual(coordinator.timers, [])
        pipeline.expire_managed_positions.assert_not_called()
        coordinator.finish(False, [])
        coordinator.expire_managed_positions(self.deadline)
        pipeline.expire_managed_positions.assert_not_called()
        coordinator.begin()
        coordinator.finish(True, [])
        coordinator.expire_managed_positions(self.deadline)
        pipeline.expire_managed_positions.assert_called_once_with(self.deadline)

    def test_recovery_after_deadline_persists_one_final_with_qualified_price_age(self):
        from active_trade_recovery import ActiveTradeChronologicalReconciler
        from trade_monitor import MarketEvent

        store = AtomicStore(self.record)
        store.generation_key = "generation"
        now = self.deadline + timedelta(minutes=5, microseconds=321456)
        replay = ActiveTradeChronologicalReconciler(None, store, "worker", now_fn=lambda: now)
        replay.lua = store
        replay._events = lambda *args: [MarketEvent("TRADE", self.at, 0, 3.63)]
        with patch("ipr.review_flags.DISPLAY_CENT_RULE_ENABLED", True):
            result = replay.reconcile(self.record)
            replay.reconcile(result["trade"])
        self.assertEqual(store.writes, 1)
        event = json.loads(store.get(key_outbox(result["trade"]["managed_event_id"])))
        stage, = event["payload"]["managed_stages"]
        self.assertEqual(stage["last_price_age_seconds"], 7500.321456)
        self.assertIn("2 ساعة و5 دقيقة", managed_messages(event)[0][2])

    def test_trade_at_deadline_and_maintenance_in_either_order_write_one_final(self):
        from types import SimpleNamespace
        from entry_engine import SIPTrade
        from production_pipeline import ProductionDecisionPipeline

        for trade_first in (True, False):
            with self.subTest(trade_first=trade_first):
                pipeline = ProductionDecisionPipeline.__new__(ProductionDecisionPipeline)
                store = AtomicStore(self.record)
                pipeline.r = pipeline.lua = store
                pipeline.worker_id = "worker"
                pipeline.leadership = SimpleNamespace(
                    require_current=lambda: SimpleNamespace(leader_generation=1))
                pipeline._active_by_symbol = {"COYA": self.record}
                market = lambda: pipeline._monitor_trade(
                    "COYA", SIPTrade(3.69, self.deadline, self.deadline))
                maintenance = lambda: pipeline.expire_managed_positions.__wrapped__(
                    pipeline, self.deadline)
                with patch("ipr.review_flags.DISPLAY_CENT_RULE_ENABLED", True):
                    for operation in ((market, maintenance) if trade_first else (maintenance, market)):
                        operation()
                self.assertEqual(store.writes, 1)
                saved = json.loads(store.get(key_trade("trade")))
                self.assertEqual(saved["state"], "MONITORING_EXPIRED")

    def test_telegram_receipt_and_reply_shape_without_network(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from messages_only import TelegramHTTP

        connection = Mock()
        connection.getresponse.return_value = SimpleNamespace(
            status=200, read=lambda _: b'{"ok":true,"result":{"message_id":42}}')
        transport = TelegramHTTP(SimpleNamespace(chat_id="test", token="test"),
                                 connection_factory=Mock(return_value=connection))
        self.assertEqual(transport.post_receipt("follow-up", reply_to=41), ("SENT", 42))
        body = json.loads(connection.request.call_args.args[2])
        self.assertEqual(body["reply_parameters"], {
            "message_id": 41, "allow_sending_without_reply": True,
        })
        self.assertEqual(transport.post("entry"), "SENT")
        body = json.loads(connection.request.call_args.args[2])
        self.assertNotIn("reply_parameters", body)

    def test_fresh_sender_replies_from_durable_ledger_and_logs_missing_link(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        from unittest.mock import Mock

        from ipr.sender import Ledger, Sender

        rows = {}
        redis = SimpleNamespace(
            get=lambda key: rows.get(key),
            set=lambda key, value, *, ex: ex == 172800 and not rows.update({key: value}),
        )
        runtime = SimpleNamespace(check_session=lambda: None,
                                  leader=SimpleNamespace(require_current=lambda: None),
                                  a=SimpleNamespace(checks=lambda: None, transport_trusted=True,
                                                    recovering=set()))
        def fresh_sender():
            sender = Sender.__new__(Sender)
            sender.r = runtime
            sender.ledger = Ledger(redis, runtime.leader)
            import hashlib
            sender.ledger.start = lambda tid, kind, attempt: (
                hashlib.sha256((tid + "\0" + kind).encode()).hexdigest(), "ALLOW")
            sender.ledger.finish = Mock()
            sender.transport = SimpleNamespace(post_receipt=Mock(return_value=("SENT", 42)))
            return sender

        log = StringIO()
        event = {"event_id": "event", "payload": {"event_ts": self.at.isoformat(),
                                                 "trigger_metadata": {"size": 200, "conditions": ["@"],
                                                                      "price_eligible": True}}}
        with redirect_stdout(log):
            fresh_sender().deliver("trade", "ENTRY", "ENTRY", "COYA", "entry", event, self.record)
            after_restart = fresh_sender()
            for kind in ("T1", "POST_T1_EXIT", "FINAL"):
                after_restart.deliver("trade", kind, kind, "COYA", "follow-up", event, self.record)
                after_restart.transport.post_receipt.assert_called_with("follow-up", reply_to=42)
            after_restart.deliver("legacy", "FINAL", "FINAL", "COYA", "unlinked", event, self.record)
            after_restart.transport.post_receipt.assert_called_with("unlinked", reply_to=None)
        records = [json.loads(line) for line in log.getvalue().splitlines()]
        self.assertEqual(records[-1]["reply_reason"], "ENTRY_MESSAGE_ID_MISSING")
        self.assertEqual(records[-1]["market_trade_time_utc"], "UNKNOWN")
        self.assertEqual(records[0]["market_trade_size"], 200)
        self.assertEqual(records[0]["market_trade_conditions"], ["@"])
        self.assertIs(records[0]["market_trade_price_eligible"], True)

    def test_missing_sip_metadata_allows_only_stop_when_enabled(self):
        from ipr.price_policy import missing_metadata_stop_allowed, trade_price_allowed

        with patch("ipr.review_flags.SIP_ELIGIBLE_PRICE_ONLY_ENABLED", True):
            for enabled_flag in (False, True):
                with patch("ipr.review_flags.SIP_MONITOR_MISSING_METADATA_ELIGIBLE_ENABLED", enabled_flag):
                    self.assertFalse(trade_price_allowed({}))
                    self.assertEqual(missing_metadata_stop_allowed({}), enabled_flag)
                    for condition in ("I", "M"):
                        self.assertFalse(missing_metadata_stop_allowed({"c": [condition]}))
        position = position_from_record(self.record, deadline=self.deadline)
        position, alerts = observe_trade(position, self.at, 3.69, eligible=False, stop_only=True)
        self.assertFalse(alerts)
        position, alerts = observe_trade(position, self.at, 3.58, eligible=False, stop_only=True)
        self.assertEqual(alerts[0].kind, "STOP")

    def test_reply_store_failures_preserve_send_result_and_allow_unlinked_send(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        from unittest.mock import Mock

        from ipr.sender import Ledger, Sender

        for command, failure, kind in (
            ("set", TimeoutError, "ENTRY"),
            ("get", TimeoutError, "T1"),
            ("set", ConnectionError, "ENTRY"),
            ("get", ConnectionError, "FINAL"),
        ):
            with self.subTest(command=command, failure=failure, kind=kind):
                redis = Mock()
                getattr(redis, command).side_effect = failure("private details")
                sender = Sender.__new__(Sender)
                sender.r = SimpleNamespace(
                    check_session=Mock(), leader=SimpleNamespace(require_current=Mock()),
                    a=SimpleNamespace(checks=Mock(), transport_trusted=True, recovering=set()))
                sender.ledger = Ledger(redis, sender.r.leader)
                sender.ledger.start = Mock(return_value=("identity", "ALLOW"))
                sender.ledger.finish = Mock()
                sender.transport = SimpleNamespace(post_receipt=Mock(return_value=("SENT", 42)))
                log = StringIO()
                with redirect_stdout(log):
                    self.assertTrue(sender.deliver("trade", kind, kind, "COYA", "alert",
                                                   {"event_id": "event", "payload": {}}, self.record))
                sender.transport.post_receipt.assert_called_once_with("alert", reply_to=None)
                getattr(redis, command).assert_called_once()
                self.assertEqual(sender.ledger.finish.call_args.args[-1], "SENT")
                row = json.loads(log.getvalue())
                self.assertEqual(row["reply_link_error"], failure.__name__)
                self.assertEqual(row["reply_reason"], "ENTRY_MESSAGE_ID_LOOKUP_FAILED"
                                 if command == "get" else "ENTRY_MESSAGE_ID_SAVE_FAILED")
                self.assertNotIn("private details", log.getvalue())

    def test_sip_metadata_session_summary_serializes_counts_and_scope(self):
        from types import SimpleNamespace
        from ipr.price_policy import metadata_summary

        pipeline = SimpleNamespace(session="2026-11-25")
        self.assertIsNone(metadata_summary(pipeline, self.at, "SESSION_CLOSED"))
        pipeline._sip_metadata_counts = {"TOTAL": 12, "TAPE_FIELD_MISSING": 2}
        row = json.loads(json.dumps(metadata_summary(pipeline, self.at, "SESSION_CLOSED")))
        self.assertEqual(row, {
            "stage": "SIP_METADATA_SESSION_SUMMARY", "session": "2026-11-25",
            "at": self.at.isoformat(), "exit_reason": "SESSION_CLOSED",
            "scope": "process_since_start", "counts": {"TOTAL": 12, "TAPE_FIELD_MISSING": 2},
        })

    def test_metadata_reporter_boot_hourly_and_shutdown_are_observational(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from ipr.price_policy import MetadataReporter

        pipeline = SimpleNamespace(session="2026-11-25")
        sink = Mock()
        reporter = MetadataReporter(pipeline, sink)
        reporter.tick(self.at, 100)
        pipeline._sip_metadata_counts = {"TOTAL": 13}
        reporter.tick(self.at + timedelta(seconds=3599), 3699)
        reporter.tick(self.at + timedelta(hours=1), 3700)
        reporter.report(self.deadline, "SESSION_CLOSED")
        rows = [call.args[0] for call in sink.call_args_list]
        self.assertEqual([row["exit_reason"] for row in rows], ["BOOT", "HOURLY", "SESSION_CLOSED"])
        self.assertEqual([row["counts"] for row in rows], [{}, {"TOTAL": 13}, {"TOTAL": 13}])
        self.assertEqual(len({row["process_id"] for row in rows}), 1)
        sink.side_effect = RuntimeError("sink unavailable")
        reporter.tick(self.deadline, 7300)
        self.assertEqual(vars(pipeline), {"session": "2026-11-25", "_sip_metadata_counts": {"TOTAL": 13}})

    def test_filtered_study_tracks_break_even_without_canonical_writes(self):
        from entry_engine import SIPTrade
        from ipr.filtered_positions import FilteredPositions

        events = []
        study = FilteredPositions(events.append)
        levels = calculate_display_levels(3.62, 3.582, 3.658, 3.696)
        study.add("COYA", "op", self.at, {"entry": 3.62}, levels, 7200)
        study.trade("COYA", SIPTrade(3.65, self.at, self.at))
        later = self.at + timedelta(seconds=1)
        study.trade("COYA", SIPTrade(3.62, later, later))
        study.tick(self.deadline)
        self.assertEqual([event["event_type"] for event in events], ["ENTRY", "T1", "POST_T1_EXIT"])
        self.assertEqual(events[-1]["transition"]["result_r"], "0.375")
        self.assertEqual(events[-1]["classification"], "مستبعد بالفلتر")
        self.assertFalse(study.active)
        from ipr.scorecard_managed import filtered_close_summary

        summaries = filtered_close_summary(events)
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["outcome_displayed_R"], "0.375")
        self.assertEqual(summaries[0]["classification"], "مستبعد بالفلتر")


    def test_scorecard_preserves_old_values_and_matches_full_identity(self):
        import csv
        from io import StringIO
        from ipr.scorecard_managed import write_scorecard

        original = ("\ufeffdate_riyadh,symbol,entry_time_riyadh,outcome_R,notes\n"
                    "2026-11-25,COYA,22:00:00,+1R,حكم سابق\n"
                    "2026-11-25,COYA,22:05:00,-1R,حكم آخر\n")
        destination = StringIO()
        write_scorecard(StringIO(original), destination,
                        {("2026-11-25", "COYA", "22:05:00"): "0.375"})
        rows = list(csv.DictReader(StringIO(destination.getvalue())))
        self.assertEqual([row.pop("outcome_displayed_R") for row in rows], ["UNKNOWN", "0.375"])
        self.assertEqual(rows, list(csv.DictReader(StringIO(original.removeprefix("\ufeff")))))

    def test_message_r_rounds_only_the_rendered_value(self):
        from decimal import Decimal
        for numerator, risk, expected in [(5, 7, "+0.71"), (5, 6, "+0.83"),
                                           (5, 9, "+0.56"), (-5, 7, "-0.71")]:
            with self.subTest(risk=risk, numerator=numerator):
                value = str(Decimal(numerator) / risk)
                stage = {"kind": "STOP", "level_cents": 350, "stop_cents": 350, "result_r": value}
                event = {"symbol": "X", "event_id": "stop", "event_type": "STOP",
                         "payload": {"trade_id": "X", "managed_stages": [stage], "notify_each_level": False}}
                self.assertIn(f"({expected}R)", managed_messages(event)[0][2])
                self.assertEqual(stage["result_r"], value)

    def test_final_instruction_and_price_age(self):
        for age, expected in [(0.4, "0 ثانية"), (59, "59 ثانية"), (65, "1 دقيقة و5 ثانية"),
                              (7500, "2 ساعة و5 دقيقة"), (None, "آخر سعر مؤهل غير متاح")]:
            for remaining in (True, False):
                with self.subTest(age=age, remaining=remaining):
                    stage = {"kind": "FINAL", "level_cents": None, "stop_cents": None,
                             "last_price": "3.62" if age is not None else None,
                             "last_price_age_seconds": age, "remaining_only": remaining}
                    event = {"symbol": "X", "event_id": "final", "event_type": "FINAL",
                             "payload": {"trade_id": "X", "managed_stages": [stage], "notify_each_level": False}}
                    message = managed_messages(event)[0][2]
                    self.assertIn(expected, message)
                    self.assertTrue(message.endswith("بع الباقي" if remaining else "بع الكل"))
