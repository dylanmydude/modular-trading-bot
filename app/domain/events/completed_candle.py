"""Completed-candle event visible to indicators and strategies."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.domain.models.market_data import (
    CandleValidationStatus,
    CompletedCandle,
    InstrumentId,
    validate_completed_candle_values,
)
from app.domain.value_objects.time import CandleInterval


@dataclass(frozen=True, slots=True)
class CompletedCandleEvent:
    """The complete and validated close-boundary market event."""

    instrument: InstrumentId
    interval: CandleInterval
    open_timestamp: datetime
    close_timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    source_identity: str
    closed: bool
    validation_status: CandleValidationStatus

    def __post_init__(self) -> None:
        validate_completed_candle_values(
            instrument=self.instrument,
            interval=self.interval,
            open_timestamp=self.open_timestamp,
            close_timestamp=self.close_timestamp,
            open_price=self.open,
            high_price=self.high,
            low_price=self.low,
            close_price=self.close,
            volume=self.volume,
            source_identity=self.source_identity,
            closed=self.closed,
            validation_status=self.validation_status,
        )

    @classmethod
    def from_candle(cls, candle: CompletedCandle) -> "CompletedCandleEvent":
        """Project a validated completed candle into its close event."""
        if not isinstance(candle, CompletedCandle):
            raise TypeError("candle must be a CompletedCandle")
        return cls(
            instrument=candle.instrument,
            interval=candle.interval,
            open_timestamp=candle.open_timestamp,
            close_timestamp=candle.close_timestamp,
            open=candle.open,
            high=candle.high,
            low=candle.low,
            close=candle.close,
            volume=candle.volume,
            source_identity=candle.source_identity,
            closed=candle.closed,
            validation_status=candle.validation_status,
        )


def require_completed_candle_event(value: object) -> CompletedCandleEvent:
    """Fail closed when a non-close event reaches close-only processing."""
    if type(value) is not CompletedCandleEvent:
        raise TypeError("CompletedCandleEvent required")
    return value
