"""Exact Decimal fixtures for completed-candle indicator tests."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.models.market_data import BTC_USDT, CandleValidationStatus
from app.domain.value_objects.time import CandleInterval

BASE_OPEN = datetime(2024, 1, 1, tzinfo=UTC)
FIXTURE_PATH = Path("tests/fixtures/indicators/known_values.json")

type EventFactory = Callable[..., CompletedCandleEvent]


@pytest.fixture
def known_values() -> dict[str, Any]:
    """Load independently specified exact values as strings, never floats."""
    value: dict[str, Any] = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return value


@pytest.fixture
def make_event() -> EventFactory:
    """Construct one valid, completed 15-minute candle event."""

    def factory(
        index: int = 0,
        *,
        open_timestamp: datetime | None = None,
        close: Decimal = Decimal("100"),
        open_price: Decimal | None = None,
        high: Decimal | None = None,
        low: Decimal | None = None,
        volume: Decimal = Decimal("1"),
    ) -> CompletedCandleEvent:
        timestamp = open_timestamp or BASE_OPEN + timedelta(minutes=15 * index)
        actual_open = close if open_price is None else open_price
        actual_high = max(actual_open, close) if high is None else high
        actual_low = min(actual_open, close) if low is None else low
        return CompletedCandleEvent(
            instrument=BTC_USDT,
            interval=CandleInterval.FIFTEEN_MINUTES,
            open_timestamp=timestamp,
            close_timestamp=timestamp + timedelta(minutes=15),
            open=actual_open,
            high=actual_high,
            low=actual_low,
            close=close,
            volume=volume,
            source_identity=f"fixture:{timestamp.isoformat()}",
            closed=True,
            validation_status=CandleValidationStatus.VALIDATED,
        )

    return factory
