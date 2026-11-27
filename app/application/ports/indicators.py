"""Completed-candle-only indicator engine port."""

from typing import Protocol

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.models.market_data import IndicatorSnapshot, InstrumentId


class IndicatorEngine(Protocol):
    """Build and update deterministic indicator state only at candle close."""

    def update(self, event: CompletedCandleEvent) -> IndicatorSnapshot:
        """Consume exactly one validated close event and return its snapshot."""
        ...

    def reset(self, instrument: InstrumentId) -> None:
        """Discard invalid state before a deterministic history rebuild."""
        ...
