"""Process-local study of signals suppressed by minimum stop width."""
from dataclasses import asdict
from datetime import datetime, timedelta

from trade_monitor import MarketEvent, MonitorEvent, TradeState, apply_event

from .managed_position import ManagedPosition, expire, observe_trade


class FilteredPositions:
    def __init__(self, emit):
        self.emit = emit
        self.active = {}

    def add(self, symbol, opid, at, raw, levels, horizon):
        identity = (symbol, opid)
        row = {"symbol": symbol, "opid": opid, "raw_levels": raw,
               "display_levels_cents": vars(levels) if levels else None,
               "entry_time_utc": at.isoformat()}
        deadline = at + timedelta(seconds=horizon)
        position = (ManagedPosition(levels, deadline) if levels else TradeState(
            "ACTIVE_PRE_T1", raw["entry"], raw["stop"], raw["t1"], raw["t2"], deadline))
        self.active[identity] = (row, position)
        self._emit(row, "ENTRY", at, {})

    def _emit(self, row, kind, at, extra):
        self.emit({"stage": "FILTERED_POSITION", **row, **extra, "event_type": kind,
                   "classification": "مستبعد بالفلتر", "event_time_utc": at.isoformat()})

    def trade(self, symbol, trade):
        for identity, (row, position) in tuple(self.active.items()):
            if identity[0] != symbol or trade.trade_ts < datetime.fromisoformat(row["entry_time_utc"]):
                continue
            if isinstance(position, TradeState):
                self._legacy(identity, row, position, MarketEvent(
                    "TRADE", trade.trade_ts, trade.sequence, trade.price, trade.eligible))
                continue
            updated, alerts = observe_trade(position, trade.trade_ts, trade.price,
                                             eligible=trade.eligible, stop_only=trade.stop_only)
            self._update(identity, row, updated, alerts, trade.trade_ts)

    def tick(self, now):
        for identity, (row, position) in tuple(self.active.items()):
            if isinstance(position, ManagedPosition):
                updated, alerts = expire(position, now)
                self._update(identity, row, updated, alerts, now)
            elif now > position.monitoring_deadline:
                self._legacy(identity, row, position, MarketEvent("TIMEOUT", now, 0))

    def _legacy(self, identity, row, position, event):
        updated, alert = apply_event(position, event)
        if updated.state in {"ACTIVE_PRE_T1", "ACTIVE_POST_T1"}:
            self.active[identity] = (row, updated)
        else:
            self.active.pop(identity)
        if alert is not MonitorEvent.NONE:
            kind = "FINAL" if alert is MonitorEvent.MONITORING_EXPIRED else alert.value
            result = {"STOP": "-1", "T2": "2"}.get(kind, "UNKNOWN")
            self._emit(row, kind, event.event_ts, {"result_r": result})

    def _update(self, identity, row, position, alerts, at):
        if position.closed:
            self.active.pop(identity)
        else:
            self.active[identity] = (row, position)
        for alert in alerts:
            self._emit(row, alert.kind, at, {"transition": asdict(alert)})
