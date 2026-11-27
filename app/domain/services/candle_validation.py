"""Canonical completed-candle validation and continuity assessment."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256

from app.domain.models.market_data import (
    VERSION_ONE_INSTRUMENTS,
    CandleValidationStatus,
    CompletedCandle,
    InstrumentId,
)
from app.domain.value_objects.identifiers import CandleId
from app.domain.value_objects.time import CandleInterval, ensure_utc


class CandleValidationCode(StrEnum):
    """Stable machine-readable market-data validation outcomes."""

    CANDLE_ID_INVALID = "CANDLE_ID_INVALID"
    INSTRUMENT_UNSUPPORTED = "INSTRUMENT_UNSUPPORTED"
    INTERVAL_UNSUPPORTED = "INTERVAL_UNSUPPORTED"
    OPEN_TIMESTAMP_NOT_UTC = "OPEN_TIMESTAMP_NOT_UTC"
    OPEN_TIMESTAMP_MISALIGNED = "OPEN_TIMESTAMP_MISALIGNED"
    CLOSE_TIMESTAMP_NOT_UTC = "CLOSE_TIMESTAMP_NOT_UTC"
    CLOSE_TIMESTAMP_MISMATCH = "CLOSE_TIMESTAMP_MISMATCH"
    SOURCE_CANDLE_INCOMPLETE = "SOURCE_CANDLE_INCOMPLETE"
    CLOSE_BOUNDARY_NOT_REACHED = "CLOSE_BOUNDARY_NOT_REACHED"
    PRICE_NOT_DECIMAL = "PRICE_NOT_DECIMAL"
    PRICE_NOT_FINITE = "PRICE_NOT_FINITE"
    PRICE_NOT_POSITIVE = "PRICE_NOT_POSITIVE"
    VOLUME_NOT_DECIMAL = "VOLUME_NOT_DECIMAL"
    VOLUME_NOT_FINITE = "VOLUME_NOT_FINITE"
    VOLUME_NEGATIVE = "VOLUME_NEGATIVE"
    HIGH_BELOW_OHLC = "HIGH_BELOW_OHLC"
    LOW_ABOVE_OHLC = "LOW_ABOVE_OHLC"
    SOURCE_IDENTITY_MISSING = "SOURCE_IDENTITY_MISSING"
    IDENTICAL_DUPLICATE = "IDENTICAL_DUPLICATE"
    CONFLICTING_CANDLE = "CONFLICTING_CANDLE"
    CANDLE_GAP = "CANDLE_GAP"
    CANDLE_OUT_OF_ORDER = "CANDLE_OUT_OF_ORDER"
    CANDLE_OUTSIDE_REQUESTED_RANGE = "CANDLE_OUTSIDE_REQUESTED_RANGE"


@dataclass(frozen=True, slots=True)
class CanonicalCandleCandidate:
    """Untrusted canonical fields before construction of a completed candle."""

    candle_id: object
    instrument: object
    interval: object
    open_timestamp: object
    close_timestamp: object
    open: object
    high: object
    low: object
    close: object
    volume: object
    source_identity: object
    closed: object

    @classmethod
    def from_completed_candle(cls, candle: CompletedCandle) -> CanonicalCandleCandidate:
        """Copy a domain candle into the defensive validation boundary."""
        if not isinstance(candle, CompletedCandle):
            raise TypeError("candle must be a CompletedCandle")
        return cls(
            candle_id=candle.candle_id,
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
        )


@dataclass(frozen=True, slots=True)
class CandleValidationResult:
    """Validation evidence and the canonical candle when eligible."""

    validation_codes: tuple[CandleValidationCode, ...]
    candle: CompletedCandle | None

    @property
    def is_valid(self) -> bool:
        """Return whether a canonical completed candle was produced."""
        return self.candle is not None and not self.validation_codes


@dataclass(frozen=True, slots=True)
class CandleSequenceAssessment:
    """Chronology evidence for one ordered import page or complete dataset."""

    validation_codes: tuple[CandleValidationCode, ...]
    first_problem_open_time: datetime | None
    duplicate_count: int

    @property
    def is_contiguous(self) -> bool:
        """Treat identical duplicates as harmless but expose their count."""
        blocking = set(self.validation_codes) - {
            CandleValidationCode.IDENTICAL_DUPLICATE
        }
        return not blocking


class CanonicalCandleValidator:
    """Validate exact version-one candle invariants without coercion."""

    def validate(
        self,
        candidate: CanonicalCandleCandidate,
        *,
        observed_at: datetime,
    ) -> CandleValidationResult:
        """Return stable codes instead of allowing invalid values into the domain."""
        observed = ensure_utc(observed_at, "observation timestamp")
        codes: list[CandleValidationCode] = []

        candle_id = candidate.candle_id
        if not isinstance(candle_id, CandleId):
            codes.append(CandleValidationCode.CANDLE_ID_INVALID)

        instrument = candidate.instrument
        if not isinstance(instrument, InstrumentId) or instrument not in VERSION_ONE_INSTRUMENTS:
            codes.append(CandleValidationCode.INSTRUMENT_UNSUPPORTED)

        interval = candidate.interval
        if interval is not CandleInterval.FIFTEEN_MINUTES:
            codes.append(CandleValidationCode.INTERVAL_UNSUPPORTED)

        open_timestamp = self._utc_timestamp(
            candidate.open_timestamp,
            CandleValidationCode.OPEN_TIMESTAMP_NOT_UTC,
            codes,
        )
        close_timestamp = self._utc_timestamp(
            candidate.close_timestamp,
            CandleValidationCode.CLOSE_TIMESTAMP_NOT_UTC,
            codes,
        )
        if open_timestamp is not None and (
            open_timestamp.minute % 15 != 0
            or open_timestamp.second != 0
            or open_timestamp.microsecond != 0
        ):
            codes.append(CandleValidationCode.OPEN_TIMESTAMP_MISALIGNED)
        if open_timestamp is not None and close_timestamp is not None:
            if close_timestamp != open_timestamp + timedelta(minutes=15):
                codes.append(CandleValidationCode.CLOSE_TIMESTAMP_MISMATCH)
            if observed < close_timestamp:
                codes.append(CandleValidationCode.CLOSE_BOUNDARY_NOT_REACHED)

        if candidate.closed is not True:
            codes.append(CandleValidationCode.SOURCE_CANDLE_INCOMPLETE)

        price_values: dict[str, Decimal] = {}
        for field_name in ("open", "high", "low", "close"):
            value = getattr(candidate, field_name)
            if not isinstance(value, Decimal):
                self._append_once(codes, CandleValidationCode.PRICE_NOT_DECIMAL)
            elif not value.is_finite():
                self._append_once(codes, CandleValidationCode.PRICE_NOT_FINITE)
            elif value <= Decimal(0):
                self._append_once(codes, CandleValidationCode.PRICE_NOT_POSITIVE)
            else:
                price_values[field_name] = value

        volume = candidate.volume
        if not isinstance(volume, Decimal):
            codes.append(CandleValidationCode.VOLUME_NOT_DECIMAL)
        elif not volume.is_finite():
            codes.append(CandleValidationCode.VOLUME_NOT_FINITE)
        elif volume < Decimal(0):
            codes.append(CandleValidationCode.VOLUME_NEGATIVE)

        if len(price_values) == 4:
            if price_values["high"] < max(
                price_values["open"],
                price_values["low"],
                price_values["close"],
            ):
                codes.append(CandleValidationCode.HIGH_BELOW_OHLC)
            if price_values["low"] > min(
                price_values["open"],
                price_values["high"],
                price_values["close"],
            ):
                codes.append(CandleValidationCode.LOW_ABOVE_OHLC)

        source_identity = candidate.source_identity
        if not isinstance(source_identity, str) or not source_identity.strip():
            codes.append(CandleValidationCode.SOURCE_IDENTITY_MISSING)

        ordered_codes = tuple(dict.fromkeys(codes))
        if ordered_codes:
            return CandleValidationResult(validation_codes=ordered_codes, candle=None)

        assert isinstance(candle_id, CandleId)
        assert isinstance(instrument, InstrumentId)
        assert interval is CandleInterval.FIFTEEN_MINUTES
        assert open_timestamp is not None
        assert close_timestamp is not None
        assert isinstance(volume, Decimal)
        assert isinstance(source_identity, str)
        candle = CompletedCandle(
            candle_id=candle_id,
            instrument=instrument,
            interval=interval,
            open_timestamp=open_timestamp,
            close_timestamp=close_timestamp,
            open=price_values["open"],
            high=price_values["high"],
            low=price_values["low"],
            close=price_values["close"],
            volume=volume,
            source_identity=source_identity,
            closed=True,
            validation_status=CandleValidationStatus.VALIDATED,
        )
        return CandleValidationResult(validation_codes=(), candle=candle)

    @staticmethod
    def _utc_timestamp(
        value: object,
        code: CandleValidationCode,
        codes: list[CandleValidationCode],
    ) -> datetime | None:
        if (
            not isinstance(value, datetime)
            or value.tzinfo is None
            or value.utcoffset() is None
            or value.utcoffset() != timedelta(0)
        ):
            codes.append(code)
            return None
        return value

    @staticmethod
    def _append_once(
        codes: list[CandleValidationCode],
        code: CandleValidationCode,
    ) -> None:
        if code not in codes:
            codes.append(code)


def canonical_candle_payload(candle: CompletedCandle) -> dict[str, str | bool]:
    """Create the stable exact-value representation used for hashing and evidence."""
    if not isinstance(candle, CompletedCandle):
        raise TypeError("candle must be a CompletedCandle")
    return {
        "instrument": str(candle.instrument),
        "interval": candle.interval.value,
        "open_timestamp": _utc_text(candle.open_timestamp),
        "close_timestamp": _utc_text(candle.close_timestamp),
        "open": format(candle.open, "f"),
        "high": format(candle.high, "f"),
        "low": format(candle.low, "f"),
        "close": format(candle.close, "f"),
        "volume": format(candle.volume, "f"),
        "source_identity": candle.source_identity,
        "closed": candle.closed,
    }


def canonical_candle_checksum(candle: CompletedCandle) -> bytes:
    """Hash the canonical candle representation with SHA-256."""
    payload = canonical_candle_payload(candle)
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return sha256(canonical).digest()


def assess_candle_sequence(
    candles: tuple[CompletedCandle, ...],
    *,
    expected_start: datetime,
    expected_end: datetime,
    interval: CandleInterval,
    require_full_range: bool,
) -> CandleSequenceAssessment:
    """Assess source ordering, duplicates and missing intervals deterministically."""
    start = ensure_utc(expected_start, "expected start")
    end = ensure_utc(expected_end, "expected end")
    if interval is not CandleInterval.FIFTEEN_MINUTES:
        raise ValueError("version one supports only 15-minute candle continuity")
    if end <= start:
        raise ValueError("expected end must be after expected start")

    codes: list[CandleValidationCode] = []
    first_problem: datetime | None = None
    duplicate_count = 0
    previous: CompletedCandle | None = None

    for candle in candles:
        opening = candle.open_timestamp
        if opening < start or opening >= end:
            _record_sequence_problem(
                codes,
                CandleValidationCode.CANDLE_OUTSIDE_REQUESTED_RANGE,
            )
            first_problem = first_problem or opening
        if previous is not None:
            if opening < previous.open_timestamp:
                _record_sequence_problem(codes, CandleValidationCode.CANDLE_OUT_OF_ORDER)
                first_problem = first_problem or opening
            elif opening == previous.open_timestamp:
                if canonical_candle_checksum(candle) == canonical_candle_checksum(previous):
                    _record_sequence_problem(codes, CandleValidationCode.IDENTICAL_DUPLICATE)
                    duplicate_count += 1
                else:
                    _record_sequence_problem(codes, CandleValidationCode.CONFLICTING_CANDLE)
                    first_problem = first_problem or opening
            elif opening != previous.open_timestamp + interval.duration:
                _record_sequence_problem(codes, CandleValidationCode.CANDLE_GAP)
                first_problem = first_problem or previous.open_timestamp + interval.duration
        previous = candle

    if candles:
        if candles[0].open_timestamp > start:
            _record_sequence_problem(codes, CandleValidationCode.CANDLE_GAP)
            first_problem = first_problem or start
        elif candles[0].open_timestamp < start:
            _record_sequence_problem(codes, CandleValidationCode.CANDLE_OUT_OF_ORDER)
            first_problem = first_problem or candles[0].open_timestamp
        if require_full_range and candles[-1].open_timestamp + interval.duration < end:
            _record_sequence_problem(codes, CandleValidationCode.CANDLE_GAP)
            first_problem = first_problem or candles[-1].open_timestamp + interval.duration
    elif require_full_range:
        _record_sequence_problem(codes, CandleValidationCode.CANDLE_GAP)
        first_problem = start

    return CandleSequenceAssessment(
        validation_codes=tuple(codes),
        first_problem_open_time=first_problem,
        duplicate_count=duplicate_count,
    )


def _record_sequence_problem(
    codes: list[CandleValidationCode],
    code: CandleValidationCode,
) -> None:
    if code not in codes:
        codes.append(code)


def _utc_text(value: datetime) -> str:
    checked = ensure_utc(value, "timestamp")
    return checked.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


__all__ = [
    "CandleSequenceAssessment",
    "CandleValidationCode",
    "CandleValidationResult",
    "CanonicalCandleCandidate",
    "CanonicalCandleValidator",
    "assess_candle_sequence",
    "canonical_candle_checksum",
    "canonical_candle_payload",
]
