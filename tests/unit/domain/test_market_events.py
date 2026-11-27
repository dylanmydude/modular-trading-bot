"""Tests for the non-substitutable close and open event schemas."""

from dataclasses import FrozenInstanceError, fields
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest

from app.domain.events.completed_candle import (
    CompletedCandleEvent,
    require_completed_candle_event,
)
from app.domain.events.executable_open import (
    ExecutableOpenEvent,
    require_executable_open_event,
)
from app.domain.models.market_data import (
    BTC_USDT,
    CandleValidationStatus,
)
from app.domain.value_objects.time import CandleInterval

OPEN_TIMESTAMP = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)


def completed_event(**overrides: object) -> CompletedCandleEvent:
    """Create one deterministic valid close event."""
    values: dict[str, object] = {
        "instrument": BTC_USDT,
        "interval": CandleInterval.FIFTEEN_MINUTES,
        "open_timestamp": OPEN_TIMESTAMP,
        "close_timestamp": OPEN_TIMESTAMP + timedelta(minutes=15),
        "open": Decimal("100"),
        "high": Decimal("102"),
        "low": Decimal("99"),
        "close": Decimal("101"),
        "volume": Decimal("12.5"),
        "source_identity": "source-candle-1",
        "closed": True,
        "validation_status": CandleValidationStatus.VALIDATED,
    }
    values.update(overrides)
    return CompletedCandleEvent(**cast(Any, values))


def executable_open_event() -> ExecutableOpenEvent:
    """Create one deterministic valid open-only event."""
    opening_timestamp = OPEN_TIMESTAMP + timedelta(minutes=15)
    return ExecutableOpenEvent(
        instrument=BTC_USDT,
        interval=CandleInterval.FIFTEEN_MINUTES,
        opening_timestamp=opening_timestamp,
        executable_reference_open_price=Decimal("101.25"),
        source_identity="source-open-2",
        observation_timestamp=opening_timestamp,
    )


def test_completed_candle_event_contains_validated_close_data() -> None:
    """The close event exposes its complete validated OHLCV schema."""
    event = completed_event()

    assert event.closed is True
    assert event.validation_status is CandleValidationStatus.VALIDATED
    assert event.close_timestamp - event.open_timestamp == timedelta(minutes=15)


@pytest.mark.parametrize(
    ("override", "error"),
    [
        ({"closed": False}, "confirmed closed"),
        ({"validation_status": CandleValidationStatus.INVALID}, "validated status"),
        ({"open": 100.0}, "Decimal"),
        ({"high": Decimal("100.5")}, "high"),
        ({"volume": Decimal("-1")}, "negative"),
        ({"open_timestamp": datetime(2026, 1, 1)}, "timezone-aware UTC"),
    ],
)
def test_invalid_completed_candles_fail_closed(
    override: dict[str, object],
    error: str,
) -> None:
    """Incomplete, malformed or inexact close events never construct."""
    with pytest.raises((TypeError, ValueError), match=error):
        completed_event(**override)


def test_executable_open_event_has_exactly_six_fields() -> None:
    """No future high, low, close, volume or complete candle can be attached."""
    event = executable_open_event()
    expected = {
        "instrument",
        "interval",
        "opening_timestamp",
        "executable_reference_open_price",
        "source_identity",
        "observation_timestamp",
    }

    assert {field.name for field in fields(ExecutableOpenEvent)} == expected
    assert not hasattr(event, "high")
    assert not hasattr(event, "low")
    assert not hasattr(event, "close")
    assert not hasattr(event, "volume")
    assert not hasattr(event, "candle")


def test_executable_open_rejects_extra_candle_fields() -> None:
    """Constructor shape prevents incomplete-candle data from crossing the boundary."""
    opening_timestamp = OPEN_TIMESTAMP + timedelta(minutes=15)
    with pytest.raises(TypeError, match="unexpected keyword"):
        cast(Any, ExecutableOpenEvent)(
            instrument=BTC_USDT,
            interval=CandleInterval.FIFTEEN_MINUTES,
            opening_timestamp=opening_timestamp,
            executable_reference_open_price=Decimal("101.25"),
            source_identity="source-open-2",
            observation_timestamp=opening_timestamp,
            high=Decimal("200"),
        )


def test_event_types_are_rejected_at_opposite_runtime_boundaries() -> None:
    """Close-only and open-only validators cannot accept the opposite event."""
    close_event = completed_event()
    open_event = executable_open_event()

    with pytest.raises(TypeError, match="CompletedCandleEvent required"):
        require_completed_candle_event(open_event)
    with pytest.raises(TypeError, match="ExecutableOpenEvent required"):
        require_executable_open_event(close_event)


def test_events_are_immutable() -> None:
    """Visible historical facts cannot be mutated after validation."""
    event = completed_event()
    with pytest.raises(FrozenInstanceError):
        attribute = "close"
        setattr(event, attribute, Decimal("1"))
