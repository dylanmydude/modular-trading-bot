"""Previous-candle volume lookback calculation."""

from dataclasses import replace
from decimal import Decimal

from app.indicators.state import VolumeState


def update_previous_volume_average(
    state: VolumeState,
    current_volume: Decimal,
) -> tuple[VolumeState, Decimal | None]:
    """Return the average before appending the explicitly excluded current volume."""
    average = None
    if len(state.recent_volumes) == state.lookback:
        average = sum(state.recent_volumes, start=Decimal(0)) / Decimal(state.lookback)

    recent_volumes = (*state.recent_volumes, current_volume)
    if len(recent_volumes) > state.lookback:
        recent_volumes = recent_volumes[-state.lookback :]
    return replace(state, recent_volumes=recent_volumes), average
