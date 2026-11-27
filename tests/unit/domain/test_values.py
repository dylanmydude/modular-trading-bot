"""Tests for exact domain values and UTC rules."""

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, cast

import pytest

from app.domain.models.market_data import InstrumentId
from app.domain.value_objects.money import Price, Rate
from app.domain.value_objects.time import CandleInterval, ensure_candle_open_alignment, ensure_utc


def test_decimal_values_reject_binary_floats() -> None:
    """Domain constructors accept Decimal values without numeric coercion."""
    assert Price(Decimal("10.25")).value == Decimal("10.25")

    with pytest.raises(TypeError, match="Decimal"):
        Price(cast(Any, 10.25))
    with pytest.raises(ValueError, match="exceed one"):
        Rate(Decimal("1.0001"))


def test_utc_rules_reject_naive_and_non_utc_timestamps() -> None:
    """All domain instants are explicitly UTC-aware."""
    valid = datetime(2026, 1, 1, tzinfo=UTC)
    assert ensure_utc(valid, "timestamp") is valid

    with pytest.raises(ValueError, match="timezone-aware UTC"):
        ensure_utc(datetime(2026, 1, 1), "timestamp")
    with pytest.raises(ValueError, match="must use UTC"):
        ensure_utc(
            datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=2))),
            "timestamp",
        )


def test_candle_open_must_align_to_fifteen_minutes() -> None:
    """Completed candles start on exact version-one boundaries."""
    with pytest.raises(ValueError, match="15-minute boundary"):
        ensure_candle_open_alignment(
            datetime(2026, 1, 1, 0, 1, tzinfo=UTC),
            CandleInterval.FIFTEEN_MINUTES,
        )


def test_instrument_identity_is_exchange_neutral() -> None:
    """Canonical instruments use BASE/QUOTE without a venue symbol."""
    assert str(InstrumentId.parse("BTC/USDT")) == "BTC/USDT"

    with pytest.raises(ValueError):
        InstrumentId.parse("BTCUSDT")
