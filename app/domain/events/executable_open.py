"""Open-only executable-price event."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.domain.models.market_data import InstrumentId
from app.domain.value_objects.money import ensure_positive_decimal
from app.domain.value_objects.time import CandleInterval, ensure_candle_open_alignment, ensure_utc


@dataclass(frozen=True, slots=True)
class ExecutableOpenEvent:
    """Exactly six open-boundary fields with no future candle information."""

    instrument: InstrumentId
    interval: CandleInterval
    opening_timestamp: datetime
    executable_reference_open_price: Decimal
    source_identity: str
    observation_timestamp: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.instrument, InstrumentId):
            raise TypeError("instrument must be an InstrumentId")
        if not isinstance(self.interval, CandleInterval):
            raise TypeError("interval must be a CandleInterval")
        ensure_candle_open_alignment(self.opening_timestamp, self.interval)
        ensure_positive_decimal(
            self.executable_reference_open_price,
            "executable reference open price",
        )
        ensure_utc(self.observation_timestamp, "observation timestamp")
        if self.observation_timestamp < self.opening_timestamp:
            raise ValueError("observation timestamp must not precede the opening timestamp")
        if not isinstance(self.source_identity, str) or not self.source_identity.strip():
            raise ValueError("source identity must be a non-empty string")


def require_executable_open_event(value: object) -> ExecutableOpenEvent:
    """Fail closed when a close event reaches open-only execution."""
    if type(value) is not ExecutableOpenEvent:
        raise TypeError("ExecutableOpenEvent required")
    return value
