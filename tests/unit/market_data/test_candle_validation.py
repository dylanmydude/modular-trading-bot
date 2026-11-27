"""Boundary tests for canonical candle validation."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.domain.models.market_data import BTC_USDT, CompletedCandle
from app.domain.services.candle_validation import (
    CandleValidationCode,
    CanonicalCandleCandidate,
    CanonicalCandleValidator,
    assess_candle_sequence,
)
from app.domain.value_objects.identifiers import CandleId
from app.domain.value_objects.time import CandleInterval

OPEN = datetime(2024, 1, 1, tzinfo=UTC)
CLOSE = OPEN + timedelta(minutes=15)


def _candidate(**overrides: object) -> CanonicalCandleCandidate:
    values: dict[str, object] = {
        "candle_id": CandleId.new(),
        "instrument": BTC_USDT,
        "interval": CandleInterval.FIFTEEN_MINUTES,
        "open_timestamp": OPEN,
        "close_timestamp": CLOSE,
        "open": Decimal("100"),
        "high": Decimal("102"),
        "low": Decimal("99"),
        "close": Decimal("101"),
        "volume": Decimal("10"),
        "source_identity": "source:BTCUSDT:15m:1704067200000",
        "closed": True,
    }
    values.update(overrides)
    return CanonicalCandleCandidate(**values)


def _valid_candle(open_timestamp: datetime, *, close: str = "101") -> CompletedCandle:
    candidate = _candidate(
        candle_id=CandleId.new(),
        open_timestamp=open_timestamp,
        close_timestamp=open_timestamp + timedelta(minutes=15),
        close=Decimal(close),
        source_identity=f"source:{open_timestamp.isoformat()}:{close}",
    )
    result = CanonicalCandleValidator().validate(
        candidate,
        observed_at=open_timestamp + timedelta(minutes=15),
    )
    assert result.candle is not None
    return result.candle


def test_valid_completed_candle_and_zero_volume_are_eligible() -> None:
    result = CanonicalCandleValidator().validate(
        _candidate(volume=Decimal("0")),
        observed_at=CLOSE,
    )

    assert result.is_valid
    assert result.validation_codes == ()
    assert result.candle is not None
    assert result.candle.volume == Decimal("0")


@pytest.mark.parametrize(
    ("overrides", "expected_code"),
    [
        ({"volume": Decimal("-0.00000001")}, CandleValidationCode.VOLUME_NEGATIVE),
        ({"open": 100.0}, CandleValidationCode.PRICE_NOT_DECIMAL),
        ({"close": Decimal("0")}, CandleValidationCode.PRICE_NOT_POSITIVE),
        ({"high": Decimal("100")}, CandleValidationCode.HIGH_BELOW_OHLC),
        ({"low": Decimal("101.5")}, CandleValidationCode.LOW_ABOVE_OHLC),
        ({"closed": False}, CandleValidationCode.SOURCE_CANDLE_INCOMPLETE),
        ({"source_identity": ""}, CandleValidationCode.SOURCE_IDENTITY_MISSING),
    ],
)
def test_invalid_values_return_stable_codes(
    overrides: dict[str, object],
    expected_code: CandleValidationCode,
) -> None:
    result = CanonicalCandleValidator().validate(
        _candidate(**overrides),
        observed_at=CLOSE,
    )

    assert not result.is_valid
    assert result.candle is None
    assert expected_code in result.validation_codes


def test_incomplete_boundary_alignment_and_utc_fail_closed() -> None:
    validator = CanonicalCandleValidator()
    incomplete = validator.validate(
        _candidate(),
        observed_at=CLOSE - timedelta(microseconds=1),
    )
    misaligned = validator.validate(
        _candidate(
            open_timestamp=OPEN + timedelta(minutes=1),
            close_timestamp=CLOSE + timedelta(minutes=1),
        ),
        observed_at=CLOSE + timedelta(minutes=1),
    )
    naive = validator.validate(
        _candidate(
            open_timestamp=OPEN.replace(tzinfo=None),
            close_timestamp=CLOSE.replace(tzinfo=None),
        ),
        observed_at=CLOSE,
    )

    assert CandleValidationCode.CLOSE_BOUNDARY_NOT_REACHED in incomplete.validation_codes
    assert CandleValidationCode.OPEN_TIMESTAMP_MISALIGNED in misaligned.validation_codes
    assert CandleValidationCode.OPEN_TIMESTAMP_NOT_UTC in naive.validation_codes
    assert CandleValidationCode.CLOSE_TIMESTAMP_NOT_UTC in naive.validation_codes


def test_sequence_detects_gap_out_of_order_duplicate_and_conflict() -> None:
    first = _valid_candle(OPEN)
    second = _valid_candle(OPEN + timedelta(minutes=15))
    third = _valid_candle(OPEN + timedelta(minutes=30))

    gap = assess_candle_sequence(
        (first, third),
        expected_start=OPEN,
        expected_end=OPEN + timedelta(minutes=45),
        interval=CandleInterval.FIFTEEN_MINUTES,
        require_full_range=True,
    )
    out_of_order = assess_candle_sequence(
        (second, first),
        expected_start=OPEN,
        expected_end=OPEN + timedelta(minutes=30),
        interval=CandleInterval.FIFTEEN_MINUTES,
        require_full_range=True,
    )
    duplicate = assess_candle_sequence(
        (first, first, second),
        expected_start=OPEN,
        expected_end=OPEN + timedelta(minutes=30),
        interval=CandleInterval.FIFTEEN_MINUTES,
        require_full_range=True,
    )
    conflicting = replace(first, close=Decimal("100.5"))
    conflict = assess_candle_sequence(
        (first, conflicting),
        expected_start=OPEN,
        expected_end=OPEN + timedelta(minutes=15),
        interval=CandleInterval.FIFTEEN_MINUTES,
        require_full_range=True,
    )

    assert CandleValidationCode.CANDLE_GAP in gap.validation_codes
    assert CandleValidationCode.CANDLE_OUT_OF_ORDER in out_of_order.validation_codes
    assert duplicate.is_contiguous
    assert duplicate.duplicate_count == 1
    assert CandleValidationCode.CONFLICTING_CANDLE in conflict.validation_codes


def test_midnight_is_an_ordinary_contiguous_interval_boundary() -> None:
    before_midnight = _valid_candle(datetime(2024, 1, 1, 23, 45, tzinfo=UTC))
    midnight = _valid_candle(datetime(2024, 1, 2, tzinfo=UTC))

    assessment = assess_candle_sequence(
        (before_midnight, midnight),
        expected_start=before_midnight.open_timestamp,
        expected_end=midnight.close_timestamp,
        interval=CandleInterval.FIFTEEN_MINUTES,
        require_full_range=True,
    )

    assert assessment.validation_codes == ()
    assert assessment.is_contiguous
