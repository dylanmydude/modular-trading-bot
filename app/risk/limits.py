"""Fixed version-one risk limits and exact limit calculations."""

from decimal import Decimal

from app.domain.models.configuration import RiskLimits
from app.domain.value_objects.money import ensure_non_negative_decimal

RISK_PER_TRADE_RATE = Decimal("0.005")
MAXIMUM_NOTIONAL_RATE_PER_INSTRUMENT = Decimal("0.20")
MAXIMUM_DAILY_REALISED_LOSS_RATE = Decimal("0.02")
CONSECUTIVE_LOSING_TRADE_LIMIT = 3
MAXIMUM_OPEN_POSITIONS_PER_INSTRUMENT = 1

DEFAULT_RISK_LIMITS = RiskLimits(
    risk_per_trade_rate=RISK_PER_TRADE_RATE,
    maximum_notional_rate=MAXIMUM_NOTIONAL_RATE_PER_INSTRUMENT,
    maximum_daily_realised_loss_rate=MAXIMUM_DAILY_REALISED_LOSS_RATE,
    consecutive_loss_limit=CONSECUTIVE_LOSING_TRADE_LIMIT,
)


def maximum_instrument_notional(current_equity: Decimal, limits: RiskLimits) -> Decimal:
    """Return the exact current-equity notional ceiling for one instrument."""
    checked_equity = ensure_non_negative_decimal(current_equity, "current equity")
    return checked_equity * limits.maximum_notional_rate


def maximum_daily_realised_loss(
    start_of_day_equity: Decimal,
    limits: RiskLimits,
) -> Decimal:
    """Return the exact realised-loss amount that halts new entries."""
    checked_equity = ensure_non_negative_decimal(
        start_of_day_equity,
        "start-of-day equity",
    )
    return checked_equity * limits.maximum_daily_realised_loss_rate


__all__ = [
    "CONSECUTIVE_LOSING_TRADE_LIMIT",
    "DEFAULT_RISK_LIMITS",
    "MAXIMUM_DAILY_REALISED_LOSS_RATE",
    "MAXIMUM_NOTIONAL_RATE_PER_INSTRUMENT",
    "MAXIMUM_OPEN_POSITIONS_PER_INSTRUMENT",
    "RISK_PER_TRADE_RATE",
    "maximum_daily_realised_loss",
    "maximum_instrument_notional",
]
