"""SIP price eligibility shared by entry and trade monitoring.

Alpaca Market Data FAQ, stock minute-bar OC and HL eligibility, reviewed
2026-11-08: https://docs.alpaca.markets/us/docs/market-data-faq
All conditions must permit both price components for the supplied tape.
Unknown/missing metadata fails closed for ENTRY. No size threshold.
"""
from types import MappingProxyType

# Keep ingress admission independent of price eligibility. Rejected prints still
# reach the pipeline for existing event-driven expiry and diagnostic accounting.
ENTRY_PRICE_POLICY_ENFORCED = False

def price_policy_allows_entry(message):
    if not ENTRY_PRICE_POLICY_ENFORCED:
        return True
    return entry_price_eligible(message)

MINUTE_PRICE_CONDITIONS = MappingProxyType({
    'A': frozenset((' ', 'E', 'F', 'K', 'L', 'O', 'T', 'X', '5', '6')),
    'B': frozenset((' ', 'E', 'F', 'K', 'L', 'O', 'T', 'X', '5', '6')),
    'C': frozenset(('@', 'A', 'B', 'D', 'F', 'K', 'L', 'O', 'T', 'X', 'Y', '5', '6')),
    'O': frozenset(('@', 'T')),
})

def entry_price_eligible(message):
    if message.get('price_eligible') is False:
        return False
    tape = message.get('z')
    conditions = message.get('c')
    if not isinstance(tape, str) or tape not in MINUTE_PRICE_CONDITIONS:
        return False
    if not isinstance(conditions, (list, tuple)) or not conditions:
        return False
    permitted = MINUTE_PRICE_CONDITIONS[tape]
    return all(isinstance(c, str) and c in permitted for c in conditions)


def trade_price_allowed(message):
    from ipr.review_flags import SIP_ELIGIBLE_PRICE_ONLY_ENABLED

    return not SIP_ELIGIBLE_PRICE_ONLY_ENABLED or entry_price_eligible(message)


def trigger_metadata(message):
    """Preserve raw SIP metadata and report source eligibility independently of flags."""
    tape = message.get("z")
    conditions = message.get("c")
    explicit = message.get("price_eligible")
    known = (isinstance(tape, str) and tape in MINUTE_PRICE_CONDITIONS
             and isinstance(conditions, (list, tuple)) and bool(conditions)
             and all(isinstance(code, str) for code in conditions))
    eligibility = entry_price_eligible(message) if known or explicit is False else "UNKNOWN"
    return {"size": message.get("s"), "conditions": conditions,
            "tape": tape, "price_eligible": eligibility}


def metadata_issue(message):
    conditions = message.get("c")
    if message.get("price_eligible") is False:
        return "EXPLICITLY_INELIGIBLE"
    if isinstance(conditions, (list, tuple)) and any(code in ("I", "M") for code in conditions):
        return "KNOWN_NON_PRICE_CONDITION"
    if "c" not in message:
        return "CONDITIONS_FIELD_MISSING"
    if "z" not in message:
        return "TAPE_FIELD_MISSING"
    if not isinstance(conditions, (list, tuple)) or not conditions:
        return "CONDITIONS_EMPTY_OR_INVALID"
    tape = message.get("z")
    if not isinstance(tape, str) or tape not in MINUTE_PRICE_CONDITIONS:
        return "TAPE_UNKNOWN"
    if not entry_price_eligible(message):
        return "CONDITION_OUTSIDE_POLICY"
    return None


def missing_metadata_stop_allowed(message):
    from ipr.review_flags import (
        SIP_ELIGIBLE_PRICE_ONLY_ENABLED,
        SIP_MONITOR_MISSING_METADATA_ELIGIBLE_ENABLED,
    )

    return (SIP_ELIGIBLE_PRICE_ONLY_ENABLED and SIP_MONITOR_MISSING_METADATA_ELIGIBLE_ENABLED
            and metadata_issue(message) in {
                "CONDITIONS_FIELD_MISSING", "TAPE_FIELD_MISSING",
                "CONDITIONS_EMPTY_OR_INVALID", "TAPE_UNKNOWN",
            })


def metadata_summary(pipeline, at, reason):
    counts = getattr(pipeline, "_sip_metadata_counts", None)
    if counts is None:
        return None
    return {"stage": "SIP_METADATA_SESSION_SUMMARY", "session": pipeline.session,
            "at": at.isoformat(), "exit_reason": reason,
            "scope": "process_since_start", "counts": dict(counts)}


class MetadataReporter:
    """Emit process-local cumulative snapshots without reading decision state."""
    def __init__(self, pipeline, emit):
        import uuid

        self.pipeline = pipeline
        self.emit = emit
        self.process_id = uuid.uuid4().hex
        self.next_hour = None

    def tick(self, at, monotonic_now):
        if self.next_hour is None:
            reason = "BOOT"
        elif monotonic_now >= self.next_hour:
            reason = "HOURLY"
        else:
            return
        self.next_hour = monotonic_now + 3600
        self.report(at, reason)

    def report(self, at, reason):
        try:
            row = metadata_summary(self.pipeline, at, reason)
            if row is None:
                row = {"stage": "SIP_METADATA_SESSION_SUMMARY",
                       "session": self.pipeline.session, "at": at.isoformat(),
                       "exit_reason": reason, "scope": "process_since_start", "counts": {}}
            self.emit({**row, "process_id": self.process_id})
        except Exception:
            # Telemetry is best effort. The sink cannot block decisions by raising.
            pass
