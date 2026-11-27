"""Exchange-neutral public market-data provider port."""

from datetime import datetime
from typing import Protocol

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.market_data import CandlePage, InstrumentId, InstrumentRules
from app.domain.value_objects.time import CandleInterval


class MarketDataProvider(Protocol):
    """Expose completed candles and executable opens through separate operations."""

    def get_completed_candles(
        self,
        instrument: InstrumentId,
        interval: CandleInterval,
        start: datetime,
        end: datetime,
        cursor: str | None = None,
    ) -> CandlePage:
        """Fetch one canonical page containing completed candles only."""
        ...

    def get_completed_candle_event(
        self,
        instrument: InstrumentId,
        interval: CandleInterval,
        expected_open_timestamp: datetime,
    ) -> CompletedCandleEvent | None:
        """Return a confirmed close event or no event when not yet available."""
        ...

    def observe_executable_open(
        self,
        instrument: InstrumentId,
        interval: CandleInterval,
        expected_opening_timestamp: datetime,
    ) -> ExecutableOpenEvent | None:
        """Return an open-only executable observation without future candle fields."""
        ...

    def get_instrument_rules(self, instrument: InstrumentId) -> InstrumentRules:
        """Return a versioned public instrument ruleset."""
        ...
