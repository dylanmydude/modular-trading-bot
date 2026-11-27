"""Exchange-neutral market-data domain models."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from app.domain.value_objects.identifiers import CandleId, InstrumentRuleVersionId
from app.domain.value_objects.money import (
    ensure_non_negative_decimal,
    ensure_positive_decimal,
)
from app.domain.value_objects.time import (
    CandleInterval,
    ensure_candle_open_alignment,
    ensure_utc,
)

_ASSET_PATTERN = re.compile(r"^[A-Z0-9]{2,16}$")


@dataclass(frozen=True, slots=True, order=True)
class InstrumentId:
    """Canonical exchange-neutral spot instrument identity."""

    base_asset: str
    quote_asset: str

    def __post_init__(self) -> None:
        for field_name, value in (
            ("base asset", self.base_asset),
            ("quote asset", self.quote_asset),
        ):
            if not isinstance(value, str) or _ASSET_PATTERN.fullmatch(value) is None:
                raise ValueError(f"{field_name} must be an uppercase canonical asset code")
        if self.base_asset == self.quote_asset:
            raise ValueError("base and quote assets must differ")

    @classmethod
    def parse(cls, value: str) -> InstrumentId:
        """Parse a canonical `BASE/QUOTE` identifier."""
        if not isinstance(value, str):
            raise TypeError("instrument identifier must be a string")
        parts = value.split("/")
        if len(parts) != 2:
            raise ValueError("instrument identifier must use BASE/QUOTE form")
        return cls(base_asset=parts[0], quote_asset=parts[1])

    def __str__(self) -> str:
        return f"{self.base_asset}/{self.quote_asset}"


BTC_USDT = InstrumentId("BTC", "USDT")
ETH_USDT = InstrumentId("ETH", "USDT")
VERSION_ONE_INSTRUMENTS = frozenset((BTC_USDT, ETH_USDT))


class CandleValidationStatus(StrEnum):
    """Canonical candle validation outcome."""

    VALIDATED = "validated"
    INVALID = "invalid"


class DataQualityStatus(StrEnum):
    """Data eligibility recorded for strategy-facing contexts."""

    FRESH_CONTINUOUS = "fresh_continuous"
    WARMING_UP = "warming_up"
    STALE = "stale"
    GAP = "gap"
    OUT_OF_ORDER = "out_of_order"
    CONFLICT = "conflict"
    DUPLICATE = "duplicate"


def validate_completed_candle_values(
    *,
    instrument: InstrumentId,
    interval: CandleInterval,
    open_timestamp: datetime,
    close_timestamp: datetime,
    open_price: Decimal,
    high_price: Decimal,
    low_price: Decimal,
    close_price: Decimal,
    volume: Decimal,
    source_identity: str,
    closed: bool,
    validation_status: CandleValidationStatus,
) -> None:
    """Validate the complete, closed candle invariant without coercion."""
    if not isinstance(instrument, InstrumentId):
        raise TypeError("instrument must be an InstrumentId")
    if not isinstance(interval, CandleInterval):
        raise TypeError("interval must be a CandleInterval")
    ensure_candle_open_alignment(open_timestamp, interval)
    ensure_utc(close_timestamp, "close timestamp")
    if close_timestamp != open_timestamp + interval.duration:
        raise ValueError("close timestamp must be exactly one interval after open")

    checked_open = ensure_positive_decimal(open_price, "open")
    checked_high = ensure_positive_decimal(high_price, "high")
    checked_low = ensure_positive_decimal(low_price, "low")
    checked_close = ensure_positive_decimal(close_price, "close")
    ensure_non_negative_decimal(volume, "volume")
    if checked_high < max(checked_open, checked_low, checked_close):
        raise ValueError("high must be at least every other OHLC price")
    if checked_low > min(checked_open, checked_high, checked_close):
        raise ValueError("low must be at most every other OHLC price")
    if not isinstance(source_identity, str) or not source_identity.strip():
        raise ValueError("source identity must be a non-empty string")
    if closed is not True:
        raise ValueError("completed candle must be confirmed closed")
    if validation_status is not CandleValidationStatus.VALIDATED:
        raise ValueError("completed candle must have validated status")


@dataclass(frozen=True, slots=True)
class CompletedCandle:
    """Validated canonical candle value, never an executable-open event."""

    candle_id: CandleId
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
        if not isinstance(self.candle_id, CandleId):
            raise TypeError("candle_id must be a CandleId")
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


@dataclass(frozen=True, slots=True)
class InstrumentRules:
    """Versioned public instrument filters used by simulation."""

    version_id: InstrumentRuleVersionId
    instrument: InstrumentId
    minimum_quantity: Decimal
    quantity_step: Decimal
    price_tick: Decimal
    minimum_notional: Decimal
    effective_from: datetime
    observed_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.version_id, InstrumentRuleVersionId):
            raise TypeError("version_id must be an InstrumentRuleVersionId")
        if not isinstance(self.instrument, InstrumentId):
            raise TypeError("instrument must be an InstrumentId")
        ensure_non_negative_decimal(self.minimum_quantity, "minimum quantity")
        ensure_positive_decimal(self.quantity_step, "quantity step")
        ensure_positive_decimal(self.price_tick, "price tick")
        ensure_non_negative_decimal(self.minimum_notional, "minimum notional")
        ensure_utc(self.effective_from, "effective from")
        ensure_utc(self.observed_at, "observed at")


@dataclass(frozen=True, slots=True)
class CandlePage:
    """One immutable page of canonical completed candles."""

    candles: tuple[CompletedCandle, ...]
    next_cursor: str | None

    def __post_init__(self) -> None:
        if not isinstance(self.candles, tuple):
            raise TypeError("candles must be an immutable tuple")
        if self.next_cursor is not None and not self.next_cursor:
            raise ValueError("next cursor must be non-empty when present")


@dataclass(frozen=True, slots=True)
class IndicatorSnapshot:
    """Immutable indicator values produced later by the indicator engine."""

    instrument: InstrumentId
    signal_candle_open_timestamp: datetime
    daily_vwap: Decimal | None
    ema_9: Decimal | None
    previous_ema_9: Decimal | None
    ema_21: Decimal | None
    previous_ema_21: Decimal | None
    previous_volume_average_20: Decimal | None
    atr_14: Decimal | None
    ready: bool
    continuous: bool

    def __post_init__(self) -> None:
        if not isinstance(self.instrument, InstrumentId):
            raise TypeError("instrument must be an InstrumentId")
        ensure_utc(self.signal_candle_open_timestamp, "signal candle open timestamp")
        values = (
            ("daily VWAP", self.daily_vwap),
            ("EMA 9", self.ema_9),
            ("previous EMA 9", self.previous_ema_9),
            ("EMA 21", self.ema_21),
            ("previous EMA 21", self.previous_ema_21),
            ("previous volume average 20", self.previous_volume_average_20),
            ("ATR 14", self.atr_14),
        )
        for field_name, value in values:
            if value is not None:
                ensure_non_negative_decimal(value, field_name)
        if not isinstance(self.ready, bool) or not isinstance(self.continuous, bool):
            raise TypeError("indicator readiness flags must be Boolean")
