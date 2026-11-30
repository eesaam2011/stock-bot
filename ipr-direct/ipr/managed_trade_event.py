"""Persist one managed market print using the existing atomic trade/outbox operation."""
from dataclasses import asdict
from datetime import timezone

from event_ids import trade_event_id
from redis_lua_production import AtomicConflict
from runtime_provenance import stamp
from state_store import base_record, canonical_json, key_outbox, key_trade, validate_record

from .managed_position import notifications, position_record, position_state


def enabled(record):
    from .review_flags import DISPLAY_CENT_RULE_ENABLED

    return DISPLAY_CENT_RULE_ENABLED and "display_levels_cents" in record


def commit(lua, reader, worker_id, generation, expected, position, alerts, at, price,
           *, recovered=False, metadata=None):
    last = alerts[-1]
    timestamp = at.astimezone(timezone.utc).isoformat()
    kind = last.kind
    ordinal = last.level_cents if last.level_cents is not None else "deadline"
    event_id = trade_event_id(kind, expected["trade_id"], ordinal)
    stages = [
        {**asdict(alert), "trade_time_utc": timestamp if price is not None else None,
         "trade_price": price, "remaining_only": bool(position.stage),
         "result_r": alert.result_r if alert.result_r is not None else (
             str(position.levels.r_multiple(alert.level_cents))
             if alert.level_cents is not None else None)}
        for alert in alerts
    ]
    new = stamp({
        **expected, "state": position_state(position, last), "updated_at": timestamp,
        "leader_generation": generation, "worker_instance_id": worker_id,
        "managed_position": position_record(position), "managed_event_id": event_id,
    })
    out = stamp({
        **base_record("outbox", expected["session"], expected["symbol"], "PENDING", timestamp),
        "event_id": event_id, "event_type": kind, "attempt_count": 0,
        "leader_generation": generation,
        "payload": {"trade_id": expected["trade_id"], "event": kind,
                    "event_ts": timestamp, "recovered": recovered,
                    "managed_stages": stages,
                    "market_trade_time_utc": timestamp if price is not None else None,
                    "market_trade_price": price, "trigger_metadata": metadata,
                    "notify_each_level": len(notifications(alerts)) > 1,
                    "display_levels_cents": expected["display_levels_cents"]},
    })
    validate_record(new)
    validate_record(out)
    trade_key = key_trade(expected["trade_id"])
    outbox_key = key_outbox(event_id)
    try:
        lua.atomic_trade_event(worker_id, trade_key, canonical_json(expected),
                               canonical_json(new), outbox_key, canonical_json(out))
    except AtomicConflict:
        # A completed prior call may have lost its response. Verify both durable
        # identities before accepting the conflict as a retry of this print.
        import json

        trade_raw = reader.get(trade_key)
        event_raw = reader.get(outbox_key)
        if not trade_raw or not event_raw:
            raise
        saved = json.loads(trade_raw)
        event = json.loads(event_raw)
        if (saved.get("managed_event_id") != event_id
                or event.get("payload", {}).get("managed_stages") != stages):
            raise
        return saved
    return new
