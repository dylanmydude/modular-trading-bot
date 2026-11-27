"""SMA-seeded exponential moving-average calculation."""

from dataclasses import replace
from decimal import Decimal

from app.indicators.state import EmaState


def update_ema(state: EmaState, close: Decimal) -> tuple[EmaState, Decimal | None]:
    """Consume one completed close using alpha ``2 / (N + 1)``."""
    if state.value is None:
        seed_closes = (*state.seed_closes, close)
        if len(seed_closes) < state.period:
            return replace(state, seed_closes=seed_closes), None
        if len(seed_closes) != state.period:
            raise ValueError("EMA seed contains more closes than its period")
        value = sum(seed_closes, start=Decimal(0)) / Decimal(state.period)
        return replace(state, seed_closes=(), value=value), value

    alpha = Decimal(2) / Decimal(state.period + 1)
    value = (alpha * close) + ((Decimal(1) - alpha) * state.value)
    return replace(state, value=value, previous_value=state.value), value
