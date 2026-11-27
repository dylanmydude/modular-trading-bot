"""Indicator engine warm-up, continuity and replay tests."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.market_data import (
    BTC_USDT,
    CandleValidationStatus,
    CompletedCandle,
)
from app.domain.value_objects.identifiers import CandleId
from app.domain.value_objects.time import CandleInterval
from app.indicators.engine import IndicatorEngine
from app.indicators.state import IndicatorContinuityStatus

from .conftest import BASE_OPEN, EventFactory


def _warmup_events(make_event: EventFactory, count: int = 22) -> tuple[CompletedCandleEvent, ...]:
    return tuple(
        make_event(
            index,
            close=Decimal(100 + index),
            high=Decimal(101 + index),
            low=Decimal(99 + index),
            volume=Decimal(index + 1),
        )
        for index in range(count)
    )


def test_warmup_becomes_ready_on_current_plus_20_previous_candles(
    make_event: EventFactory,
) -> None:
    engine = IndicatorEngine()
    snapshots = tuple(engine.update(event) for event in _warmup_events(make_event, 22))

    assert not snapshots[19].ready
    assert snapshots[19].previous_volume_average_20 is None
    assert snapshots[20].ready
    assert snapshots[20].previous_volume_average_20 is not None
    assert snapshots[20].ema_21 is not None
    assert snapshots[20].previous_ema_21 is None
    assert snapshots[21].previous_ema_21 is not None


def test_ema_atr_and_volume_history_continue_across_midnight(
    make_event: EventFactory,
) -> None:
    engine = IndicatorEngine()
    start = datetime(2024, 1, 1, 19, 0, tzinfo=UTC)
    snapshots = []
    for index in range(21):
        close = Decimal(100 + index)
        snapshots.append(
            engine.update(
                make_event(
                    open_timestamp=start + timedelta(minutes=15 * index),
                    close=close,
                    high=close + Decimal(1),
                    low=close - Decimal(1),
                    volume=Decimal(index + 1),
                )
            )
        )

    midnight = snapshots[-1]
    assert midnight.signal_candle_open_timestamp == datetime(2024, 1, 2, tzinfo=UTC)
    assert midnight.daily_vwap == Decimal("120.000000000000000000")
    assert midnight.previous_volume_average_20 == Decimal("10.500000000000000000")
    assert midnight.ema_9 is not None
    assert midnight.ema_21 is not None
    assert midnight.atr_14 is not None
    assert midnight.ready


def test_gap_invalidates_state_until_explicit_continuous_rebuild(
    make_event: EventFactory,
) -> None:
    engine = IndicatorEngine()
    engine.update(make_event(0))
    engine.update(make_event(1))

    gap_snapshot = engine.update(make_event(3))
    state = engine.state(BTC_USDT)
    assert state is not None
    assert state.continuity_status is IndicatorContinuityStatus.GAP
    assert not gap_snapshot.continuous
    assert not gap_snapshot.ready
    assert gap_snapshot.daily_vwap is None

    still_invalid = engine.update(make_event(4))
    assert not still_invalid.continuous

    rebuilt = engine.rebuild(BTC_USDT, (make_event(0), make_event(1), make_event(2)))
    rebuilt_state = engine.state(BTC_USDT)
    assert rebuilt_state is not None
    assert rebuilt_state.continuity_status is IndicatorContinuityStatus.CONTINUOUS
    assert all(snapshot.continuous for snapshot in rebuilt)


def test_out_of_order_input_invalidates_state(make_event: EventFactory) -> None:
    engine = IndicatorEngine()
    engine.update(make_event(0))
    engine.update(make_event(1))

    snapshot = engine.update(make_event(0))
    state = engine.state(BTC_USDT)

    assert state is not None
    assert state.continuity_status is IndicatorContinuityStatus.OUT_OF_ORDER
    assert not snapshot.continuous
    assert not snapshot.ready


def test_identical_rebuilds_produce_identical_snapshots_and_state_checksum(
    make_event: EventFactory,
) -> None:
    events = _warmup_events(make_event)
    first_engine = IndicatorEngine()
    second_engine = IndicatorEngine()

    first = first_engine.rebuild(BTC_USDT, events)
    second = second_engine.rebuild(BTC_USDT, events)

    assert first == second
    assert first_engine.state(BTC_USDT) == second_engine.state(BTC_USDT)
    assert first_engine.state_checksum(BTC_USDT) == second_engine.state_checksum(BTC_USDT)


def test_executable_open_event_is_rejected_without_creating_state() -> None:
    engine = IndicatorEngine()
    opening_timestamp = BASE_OPEN + timedelta(minutes=15)
    event = ExecutableOpenEvent(
        instrument=BTC_USDT,
        interval=CandleInterval.FIFTEEN_MINUTES,
        opening_timestamp=opening_timestamp,
        executable_reference_open_price=Decimal("100"),
        source_identity="fixture:open",
        observation_timestamp=opening_timestamp,
    )

    with pytest.raises(TypeError, match="CompletedCandleEvent or CompletedCandle"):
        engine.update(event)  # type: ignore[arg-type]

    assert engine.state(BTC_USDT) is None


def test_validated_completed_candle_value_is_accepted(make_event: EventFactory) -> None:
    event = make_event(0)
    candle = CompletedCandle(
        candle_id=CandleId.new(),
        instrument=event.instrument,
        interval=event.interval,
        open_timestamp=event.open_timestamp,
        close_timestamp=event.close_timestamp,
        open=event.open,
        high=event.high,
        low=event.low,
        close=event.close,
        volume=event.volume,
        source_identity=event.source_identity,
        closed=True,
        validation_status=CandleValidationStatus.VALIDATED,
    )

    snapshot = IndicatorEngine().update(candle)

    assert snapshot.continuous
    assert snapshot.daily_vwap == Decimal("100.000000000000000000")
