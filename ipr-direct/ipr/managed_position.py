"""Pure displayed-level position transitions shared by live and replay."""
from dataclasses import dataclass, replace
from datetime import datetime

from .display_levels import DisplayLevels, normalized_price


@dataclass(frozen=True)
class ManagedPosition:
    levels: DisplayLevels
    deadline: datetime
    stage: int = 0
    stop_cents: int | None = None
    trailing_step: int = 0
    last_price: str | None = None
    last_at: datetime | None = None
    closed: bool = False


@dataclass(frozen=True)
class PositionAlert:
    kind: str
    level_cents: int | None = None
    stop_cents: int | None = None
    result_r: str | None = None
    last_price: str | None = None
    last_price_age_seconds: float | None = None


def _result(position, exit_cents):
    levels = position.levels
    result = (levels.split_exit_r(exit_cents) if position.stage
              else levels.r_multiple(exit_cents))
    return str(result)


def expire(position, now):
    if position.closed or now < position.deadline:
        return position, ()
    age = (None if position.last_at is None
           else (now - position.last_at).total_seconds())
    return replace(position, closed=True), (PositionAlert(
        "FINAL", last_price=position.last_price, last_price_age_seconds=age,
    ),)


def observe_trade(position, at, price, *, eligible, stop_only=False):
    if position.closed or (position.last_at is not None and at < position.last_at):
        return position, ()
    if at >= position.deadline:
        return expire(position, at)
    if not eligible and not stop_only:
        return position, ()
    price_decimal = normalized_price(price)
    cents = price_decimal * 100
    levels = position.levels
    default_stop = (levels.stop, levels.entry, levels.t1)[position.stage]
    stop = default_stop if position.stop_cents is None else position.stop_cents
    if eligible:
        position = replace(position, last_price=str(price_decimal), last_at=at)
    if cents <= stop:
        kind = "POST_T1_EXIT" if position.stage == 1 and stop == levels.entry else "STOP"
        return replace(position, closed=True), (PositionAlert(
            kind, level_cents=stop, stop_cents=stop, result_r=_result(position, stop),
        ),)
    if not eligible:
        return position, ()
    alerts = []
    if position.stage == 0 and cents >= levels.t1:
        position = replace(position, stage=1, stop_cents=levels.entry)
        alerts.append(PositionAlert("T1", levels.t1, levels.entry))
    if position.stage == 1 and cents >= levels.t2:
        position = replace(position, stage=2, stop_cents=levels.t1)
        alerts.append(PositionAlert("T2", levels.t2, levels.t1))
    if position.stage == 2:
        step = int((cents - levels.t2) // levels.risk)
        if step > position.trailing_step:
            previous_step = position.trailing_step
            stop = levels.t1 + step * levels.risk
            position = replace(position, trailing_step=step, stop_cents=stop)
            for crossed_step in range(previous_step + 1, step + 1):
                alerts.append(PositionAlert(
                    "TRAIL", levels.t2 + crossed_step * levels.risk,
                    levels.t1 + crossed_step * levels.risk,
                ))
    return position, tuple(alerts)


def notifications(alerts, *, per_level=None):
    """Keep the full transition history even when notification delivery is grouped."""
    from dataclasses import asdict

    if per_level is None:
        from .review_flags import MANAGED_POSITION_NOTIFY_EACH_LEVEL_ENABLED

        per_level = MANAGED_POSITION_NOTIFY_EACH_LEVEL_ENABLED
    if not alerts:
        return ()
    stages = [asdict(alert) for alert in alerts]
    if per_level:
        return tuple({"alert": stage, "stages": [stage]} for stage in stages)
    return ({"alert": stages[-1], "stages": stages},)


def position_from_record(record, *, deadline):
    levels = DisplayLevels(**record["display_levels_cents"])
    if not levels.admissible or any(type(value) is not int for value in vars(levels).values()):
        raise ValueError("INVALID_STORED_DISPLAY_LEVELS")
    saved = record.get("managed_position", {})
    return ManagedPosition(
        levels=levels, deadline=deadline,
        stage=saved.get("stage", int(record["state"] == "ACTIVE_POST_T1")),
        stop_cents=saved.get("stop_cents"), trailing_step=saved.get("trailing_step", 0),
        last_price=saved.get("last_price"),
        last_at=datetime.fromisoformat(saved["last_at"]) if saved.get("last_at") else None,
    )


def position_record(position):
    return {
        "stage": position.stage,
        "stop_cents": position.stop_cents,
        "trailing_step": position.trailing_step,
        "last_price": position.last_price,
        "last_at": position.last_at.isoformat() if position.last_at else None,
    }


def position_state(position, alert):
    if not position.closed:
        return "ACTIVE_POST_T1" if position.stage else "ACTIVE_PRE_T1"
    return {
        "FINAL": "MONITORING_EXPIRED",
        "POST_T1_EXIT": "CLOSED_POST_T1_BREAKEVEN_EXIT",
        "STOP": "CLOSED_STOP",
    }[alert.kind]


def gap_message(symbol, notification):
    """Instructions for a single notification covering more than one transition."""
    stages = notification["stages"]
    if len(stages) < 2:
        return None

    def price(cents):
        return f"{cents // 100}.{cents % 100:02d}"

    final = notification["alert"]
    first_target = next((stage for stage in stages if stage["kind"] == "T1"), None)
    reached = [stage["kind"] for stage in stages if stage["kind"] in {"T1", "T2"}]
    lines = [f"🔼 رفع الوقف {symbol} — {price(final['level_cents'])}"]
    if reached:
        lines.append("تحقق " + " و".join(reached))
    if first_target:
        lines.append(f"إذا كنت تحمل الصفقة كاملة، بع النصف الأول عند T1 ({price(first_target['level_cents'])})")
    lines.append(f"الوقف الجديد للباقي: {price(final['stop_cents'])}")
    return "\n".join(lines)
