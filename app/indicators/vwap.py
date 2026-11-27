"""Daily UTC-reset VWAP calculation."""

from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from app.indicators.state import VwapState


def update_vwap(
    state: VwapState,
    *,
    open_timestamp: datetime,
    high: Decimal,
    low: Decimal,
    close: Decimal,
    volume: Decimal,
) -> tuple[VwapState, Decimal | None]:
    """Include one completed candle and return updated daily-session VWAP."""
    session_date = open_timestamp.date()
    if state.session_date != session_date:
        state = VwapState(
            session_date=session_date,
            session_complete=(
                open_timestamp.hour == 0
                and open_timestamp.minute == 0
                and open_timestamp.second == 0
                and open_timestamp.microsecond == 0
            ),
        )

    typical_price = (high + low + close) / Decimal(3)
    cumulative_price_volume = state.cumulative_price_volume + (typical_price * volume)
    cumulative_volume = state.cumulative_volume + volume
    updated = replace(
        state,
        cumulative_price_volume=cumulative_price_volume,
        cumulative_volume=cumulative_volume,
    )
    if cumulative_volume == 0:
        return updated, None
    return updated, cumulative_price_volume / cumulative_volume
