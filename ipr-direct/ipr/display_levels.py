"""Cent-grid admission and the fixed displayed risk for a long alert."""
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP


def normalized_price(value):
    from decimal import InvalidOperation

    try:
        price = Decimal(str(value))
        if not price.is_finite() or price <= 0:
            raise ValueError("INVALID_DISPLAY_PRICE")
        return price.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError("INVALID_DISPLAY_PRICE") from exc


def _cents(value, rounding):
    price = normalized_price(value)
    if not price.is_finite() or price <= 0:
        raise ValueError("INVALID_DISPLAY_PRICE")
    return int((price * 100).to_integral_value(rounding=rounding))


@dataclass(frozen=True)
class DisplayLevels:
    entry: int
    stop: int
    buy_limit: int
    t1: int
    t2: int

    @property
    def risk(self):
        return self.entry - self.stop

    @property
    def admissible(self):
        return (
            self.stop > 0
            and self.risk >= 4
            and self.stop < self.entry < self.buy_limit < self.t1 < self.t2
        )

    def r_multiple(self, exit_cents):
        if not self.admissible:
            raise ValueError("INADMISSIBLE_DISPLAY_LEVELS")
        return Decimal(exit_cents - self.entry) / Decimal(self.risk)

    def split_exit_r(self, remaining_exit_cents):
        return (self.r_multiple(self.t1) + self.r_multiple(remaining_exit_cents)) / 2


def monitoring_prices(trade):
    from ipr.review_flags import DISPLAY_CENT_RULE_ENABLED

    raw = ("entry_alert_price", "structural_stop", "t1", "t2")
    if not DISPLAY_CENT_RULE_ENABLED or "display_levels_cents" not in trade:
        return tuple(float(trade[name]) for name in raw)
    levels = DisplayLevels(**trade["display_levels_cents"])
    if not all(type(value) is int for value in vars(levels).values()) or not levels.admissible:
        raise ValueError("INVALID_STORED_DISPLAY_LEVELS")
    return tuple(getattr(levels, name) / 100 for name in ("entry", "stop", "t1", "t2"))


def calculate_display_levels(entry, stop, t1, t2):
    entry_cents = _cents(entry, ROUND_HALF_UP)
    stop_cents = _cents(stop, ROUND_FLOOR)
    risk_cents = entry_cents - stop_cents
    absolute_cap = _cents(entry, ROUND_CEILING) + 1
    risk_cap = entry_cents + risk_cents // 4
    return DisplayLevels(
        entry=entry_cents,
        stop=stop_cents,
        buy_limit=min(absolute_cap, risk_cap),
        t1=_cents(t1, ROUND_FLOOR),
        t2=_cents(t2, ROUND_FLOOR),
    )
