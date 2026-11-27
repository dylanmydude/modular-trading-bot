"""Long-only position, frozen risk and holding-candle tests."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from app.domain.models.intents import TradeSide
from app.domain.models.portfolio import Balance, PositionStatus
from app.portfolio.positions import (
    PositionStateError,
    close_long_position,
    count_holding_candle,
    open_long_position,
)
from app.portfolio.service import PortfolioService
from tests.unit.portfolio.conftest import (
    DEFAULT_TEST_STOP_PARAMETERS,
    ENTRY_AT,
    PORTFOLIO_ID,
    build_fill,
    holding_candle,
)


def test_entry_fill_opens_position_with_frozen_stop_target_and_count_zero() -> None:
    position = open_long_position(
        portfolio_id=PORTFOLIO_ID,
        fill=build_fill(),
        stop_distance=Decimal("3"),
        stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
    )

    assert position.status is PositionStatus.OPEN
    assert position.quantity == Decimal("1")
    assert position.fixed_stop_price == Decimal("97")
    assert position.fixed_target_price == Decimal("106")
    assert position.monetary_risk == Decimal("3")
    assert position.completed_holding_candles == 0
    assert position.last_counted_candle_open_timestamp is None


def test_one_active_position_prevents_scaling_in() -> None:
    service = PortfolioService()
    first = service.apply_buy_fill(
        portfolio_id=PORTFOLIO_ID,
        order_id=build_fill().order_id,
        fill=build_fill(),
        balances=(Balance("USDT", Decimal("1000"), Decimal(0)),),
        positions=(),
        stop_distance=Decimal("3"),
        stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
    )

    with pytest.raises(PositionStateError, match="scaling"):
        service.apply_buy_fill(
            portfolio_id=PORTFOLIO_ID,
            order_id=build_fill().order_id,
            fill=build_fill(),
            balances=first.balances,
            positions=(first.position,),
            stop_distance=Decimal("3"),
            stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
        )


def test_negative_position_quantity_is_impossible() -> None:
    position = open_long_position(
        portfolio_id=PORTFOLIO_ID,
        fill=build_fill(),
        stop_distance=Decimal("3"),
        stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
    )
    with pytest.raises(ValueError, match="quantity"):
        replace(position, quantity=Decimal("-0.1"))


def test_sell_must_close_the_complete_position_and_cannot_short() -> None:
    position = open_long_position(
        portfolio_id=PORTFOLIO_ID,
        fill=build_fill(),
        stop_distance=Decimal("3"),
        stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
    )
    partial = build_fill(side=TradeSide.SELL, quantity=Decimal("0.5"))

    with pytest.raises(PositionStateError, match="exact"):
        close_long_position(position=position, fill=partial, entry_fee=Decimal("0.10"))


def test_complete_sell_closes_position_at_zero_quantity() -> None:
    buy = build_fill()
    position = open_long_position(
        portfolio_id=PORTFOLIO_ID,
        fill=buy,
        stop_distance=Decimal("3"),
        stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
    )
    sell = build_fill(side=TradeSide.SELL, price=Decimal("110"), fee=Decimal("0.11"))
    closed = close_long_position(position=position, fill=sell, entry_fee=buy.fee)

    assert closed.status is PositionStatus.CLOSED
    assert closed.quantity == Decimal(0)
    assert closed.exit_fill_id == sell.fill_id
    assert closed.closed_at == sell.filled_at


def test_stop_and_target_remain_frozen_for_position_lifetime() -> None:
    position = open_long_position(
        portfolio_id=PORTFOLIO_ID,
        fill=build_fill(),
        stop_distance=Decimal("3"),
        stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
    )
    after_first = count_holding_candle(position, holding_candle(1))
    after_second = count_holding_candle(after_first, holding_candle(2))

    assert after_second.fixed_stop_price == position.fixed_stop_price
    assert after_second.fixed_target_price == position.fixed_target_price
    assert after_second.monetary_risk == position.monetary_risk


def test_holding_candle_one_counts_only_when_it_closes() -> None:
    position = open_long_position(
        portfolio_id=PORTFOLIO_ID,
        fill=build_fill(),
        stop_distance=Decimal("3"),
        stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
    )
    assert position.completed_holding_candles == 0

    counted = count_holding_candle(position, holding_candle(1))

    assert counted.completed_holding_candles == 1
    assert counted.last_counted_candle_open_timestamp == ENTRY_AT


def test_holding_candles_15_and_16_are_exact_boundaries() -> None:
    position = open_long_position(
        portfolio_id=PORTFOLIO_ID,
        fill=build_fill(),
        stop_distance=Decimal("3"),
        stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
    )
    for number in range(1, 16):
        position = count_holding_candle(position, holding_candle(number))
    assert position.completed_holding_candles == 15
    assert position.last_counted_candle_open_timestamp == ENTRY_AT + timedelta(minutes=210)

    position = count_holding_candle(position, holding_candle(16))
    assert position.completed_holding_candles == 16
    assert position.last_counted_candle_open_timestamp == ENTRY_AT + timedelta(minutes=225)


def test_replaying_same_holding_close_does_not_increment_twice() -> None:
    position = open_long_position(
        portfolio_id=PORTFOLIO_ID,
        fill=build_fill(),
        stop_distance=Decimal("3"),
        stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
    )
    first = count_holding_candle(position, holding_candle(1))
    replay = count_holding_candle(first, holding_candle(1))

    assert replay == first
