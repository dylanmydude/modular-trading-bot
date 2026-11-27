"""Immutable state for deterministic completed-candle indicators."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256

from app.domain.models.market_data import InstrumentId
from app.domain.value_objects.time import CandleInterval


class IndicatorContinuityStatus(StrEnum):
    """Continuity state for one instrument's indicator stream."""

    EMPTY = "empty"
    CONTINUOUS = "continuous"
    GAP = "gap"
    OUT_OF_ORDER = "out_of_order"


@dataclass(frozen=True, slots=True)
class IndicatorSettings:
    """Version-one periods and reproducible Decimal calculation policy."""

    fast_ema_period: int = 9
    slow_ema_period: int = 21
    volume_lookback: int = 20
    atr_period: int = 14
    decimal_precision: int = 38
    indicator_scale: int = 18

    def __post_init__(self) -> None:
        integer_fields = (
            ("fast EMA period", self.fast_ema_period),
            ("slow EMA period", self.slow_ema_period),
            ("volume lookback", self.volume_lookback),
            ("ATR period", self.atr_period),
            ("decimal precision", self.decimal_precision),
        )
        for name, value in integer_fields:
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.fast_ema_period >= self.slow_ema_period:
            raise ValueError("fast EMA period must be less than slow EMA period")
        if (
            not isinstance(self.indicator_scale, int)
            or isinstance(self.indicator_scale, bool)
            or self.indicator_scale < 0
        ):
            raise ValueError("indicator scale must be a non-negative integer")
        if self.indicator_scale > self.decimal_precision:
            raise ValueError("indicator scale must not exceed decimal precision")


@dataclass(frozen=True, slots=True)
class VwapState:
    """Daily UTC-session VWAP accumulators."""

    session_date: date | None = None
    cumulative_price_volume: Decimal = Decimal(0)
    cumulative_volume: Decimal = Decimal(0)
    session_complete: bool = False


@dataclass(frozen=True, slots=True)
class EmaState:
    """SMA seed and recurrence state for one EMA period."""

    period: int
    seed_closes: tuple[Decimal, ...] = ()
    value: Decimal | None = None
    previous_value: Decimal | None = None


@dataclass(frozen=True, slots=True)
class VolumeState:
    """Trailing completed-candle volumes used before the current candle."""

    lookback: int
    recent_volumes: tuple[Decimal, ...] = ()


@dataclass(frozen=True, slots=True)
class AtrState:
    """Previous close, true-range seed and Wilder ATR recurrence state."""

    period: int
    previous_close: Decimal | None = None
    seed_true_ranges: tuple[Decimal, ...] = ()
    value: Decimal | None = None


@dataclass(frozen=True, slots=True)
class InstrumentIndicatorState:
    """Complete recoverable indicator state for one instrument."""

    instrument: InstrumentId
    interval: CandleInterval
    settings: IndicatorSettings
    vwap: VwapState
    ema_fast: EmaState
    ema_slow: EmaState
    volume: VolumeState
    atr: AtrState
    last_open_timestamp: datetime | None = None
    processed_candles: int = 0
    continuity_status: IndicatorContinuityStatus = IndicatorContinuityStatus.EMPTY
    invalidated_at: datetime | None = None
    expected_next_open: datetime | None = None

    @classmethod
    def initial(
        cls,
        instrument: InstrumentId,
        interval: CandleInterval,
        settings: IndicatorSettings,
    ) -> InstrumentIndicatorState:
        """Create empty state using one immutable calculation policy."""
        return cls(
            instrument=instrument,
            interval=interval,
            settings=settings,
            vwap=VwapState(),
            ema_fast=EmaState(period=settings.fast_ema_period),
            ema_slow=EmaState(period=settings.slow_ema_period),
            volume=VolumeState(lookback=settings.volume_lookback),
            atr=AtrState(period=settings.atr_period),
        )

    def checksum(self) -> bytes:
        """Return a stable SHA-256 identity over every recoverable state field."""
        payload = {
            "schema": "indicator-state-v1",
            "instrument": str(self.instrument),
            "interval": self.interval.value,
            "settings": {
                "fast_ema_period": self.settings.fast_ema_period,
                "slow_ema_period": self.settings.slow_ema_period,
                "volume_lookback": self.settings.volume_lookback,
                "atr_period": self.settings.atr_period,
                "decimal_precision": self.settings.decimal_precision,
                "indicator_scale": self.settings.indicator_scale,
            },
            "vwap": {
                "session_date": _date_text(self.vwap.session_date),
                "cumulative_price_volume": _decimal_text(
                    self.vwap.cumulative_price_volume
                ),
                "cumulative_volume": _decimal_text(self.vwap.cumulative_volume),
                "session_complete": self.vwap.session_complete,
            },
            "ema_fast": _ema_payload(self.ema_fast),
            "ema_slow": _ema_payload(self.ema_slow),
            "volume": {
                "lookback": self.volume.lookback,
                "recent_volumes": [
                    _decimal_text(value) for value in self.volume.recent_volumes
                ],
            },
            "atr": {
                "period": self.atr.period,
                "previous_close": _optional_decimal_text(self.atr.previous_close),
                "seed_true_ranges": [
                    _decimal_text(value) for value in self.atr.seed_true_ranges
                ],
                "value": _optional_decimal_text(self.atr.value),
            },
            "last_open_timestamp": _datetime_text(self.last_open_timestamp),
            "processed_candles": self.processed_candles,
            "continuity_status": self.continuity_status.value,
            "invalidated_at": _datetime_text(self.invalidated_at),
            "expected_next_open": _datetime_text(self.expected_next_open),
        }
        serialised = json.dumps(
            payload,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return sha256(serialised).digest()


def _ema_payload(state: EmaState) -> dict[str, object]:
    return {
        "period": state.period,
        "seed_closes": [_decimal_text(value) for value in state.seed_closes],
        "value": _optional_decimal_text(state.value),
        "previous_value": _optional_decimal_text(state.previous_value),
    }


def _decimal_text(value: Decimal) -> str:
    if value == 0:
        return "0"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _optional_decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else _decimal_text(value)


def _date_text(value: date | None) -> str | None:
    return None if value is None else value.isoformat()


def _datetime_text(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
