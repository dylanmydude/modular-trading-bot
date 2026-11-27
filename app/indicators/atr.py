"""True range and Wilder-smoothed ATR calculation."""

from dataclasses import replace
from decimal import Decimal

from app.indicators.state import AtrState


def true_range(
    *,
    high: Decimal,
    low: Decimal,
    previous_close: Decimal,
) -> Decimal:
    """Calculate true range from a completed candle and preceding close."""
    return max(
        high - low,
        abs(high - previous_close),
        abs(low - previous_close),
    )


def update_atr(
    state: AtrState,
    *,
    high: Decimal,
    low: Decimal,
    close: Decimal,
) -> tuple[AtrState, Decimal | None]:
    """Consume one candle using a 14-TR seed and Wilder recurrence."""
    if state.previous_close is None:
        return replace(state, previous_close=close), None

    current_true_range = true_range(
        high=high,
        low=low,
        previous_close=state.previous_close,
    )
    if state.value is None:
        seed_true_ranges = (*state.seed_true_ranges, current_true_range)
        if len(seed_true_ranges) < state.period:
            return replace(
                state,
                previous_close=close,
                seed_true_ranges=seed_true_ranges,
            ), None
        if len(seed_true_ranges) != state.period:
            raise ValueError("ATR seed contains more true ranges than its period")
        value = sum(seed_true_ranges, start=Decimal(0)) / Decimal(state.period)
        return replace(
            state,
            previous_close=close,
            seed_true_ranges=(),
            value=value,
        ), value

    value = ((state.value * Decimal(state.period - 1)) + current_true_range) / Decimal(
        state.period
    )
    return replace(state, previous_close=close, value=value), value
