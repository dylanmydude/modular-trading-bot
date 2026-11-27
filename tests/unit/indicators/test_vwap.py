"""Daily UTC-session VWAP boundary tests."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.models.market_data import BTC_USDT
from app.indicators.engine import IndicatorEngine

from .conftest import EventFactory


def _typical_price_event(
    make_event: EventFactory,
    *,
    open_timestamp: datetime,
    typical_price: Decimal,
    volume: Decimal,
) -> CompletedCandleEvent:
    return make_event(
        open_timestamp=open_timestamp,
        close=typical_price,
        high=typical_price + Decimal("2"),
        low=typical_price - Decimal("2"),
        volume=volume,
    )


def test_vwap_uses_open_date_and_resets_before_midnight_candle(
    known_values: dict[str, Any],
    make_event: EventFactory,
) -> None:
    fixture = known_values["vwap"]
    engine = IndicatorEngine()
    before_midnight = datetime(2024, 1, 1, 23, 45, tzinfo=UTC)
    midnight = datetime(2024, 1, 2, 0, 0, tzinfo=UTC)

    previous = engine.update(
        _typical_price_event(
            make_event,
            open_timestamp=before_midnight,
            typical_price=Decimal(fixture["previous_session_typical_price"]),
            volume=Decimal(fixture["previous_session_volume"]),
        )
    )
    assert previous.daily_vwap is None
    previous_state = engine.state(BTC_USDT)
    assert previous_state is not None
    assert previous_state.vwap.session_date is not None
    assert previous_state.vwap.session_date.isoformat() == "2024-01-01"
    assert previous_state.vwap.cumulative_price_volume == Decimal("20")
    assert not previous_state.vwap.session_complete

    first_new_session = engine.update(
        _typical_price_event(
            make_event,
            open_timestamp=midnight,
            typical_price=Decimal(fixture["midnight_typical_price"]),
            volume=Decimal(fixture["midnight_volume"]),
        )
    )
    assert first_new_session.daily_vwap == Decimal("20.000000000000000000")

    second_new_session = engine.update(
        _typical_price_event(
            make_event,
            open_timestamp=datetime(2024, 1, 2, 0, 15, tzinfo=UTC),
            typical_price=Decimal(fixture["second_typical_price"]),
            volume=Decimal(fixture["second_volume"]),
        )
    )
    assert second_new_session.daily_vwap == Decimal(fixture["second_vwap"])


def test_vwap_is_undefined_while_cumulative_session_volume_is_zero(
    make_event: EventFactory,
) -> None:
    engine = IndicatorEngine()

    first = engine.update(make_event(0, volume=Decimal("0")))
    second = engine.update(make_event(1, close=Decimal("110"), volume=Decimal("0")))

    assert first.daily_vwap is None
    assert second.daily_vwap is None
    assert not second.ready
