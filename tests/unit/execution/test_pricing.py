"""Exact fill equations, costs and adverse rounding tests."""

from decimal import Decimal

from app.domain.models.configuration import ExecutionAssumptions
from app.domain.models.intents import TradeSide
from app.execution.pricing import calculate_execution_price, calculate_quote_fee
from app.execution.rounding import (
    round_buy_price_up,
    round_quantity_down,
    round_sell_price_down,
)


def test_exact_default_buy_price_equation() -> None:
    result = calculate_execution_price(
        reference_price=Decimal("100.123"),
        side=TradeSide.BUY,
        assumptions=ExecutionAssumptions(),
        price_tick=Decimal("0.0000001"),
    )

    assert result.unrounded_fill_price == Decimal("100.1430246")
    assert result.fill_price == Decimal("100.1430246")


def test_exact_default_sell_price_equation() -> None:
    result = calculate_execution_price(
        reference_price=Decimal("100.123"),
        side=TradeSide.SELL,
        assumptions=ExecutionAssumptions(),
        price_tick=Decimal("0.0000001"),
    )

    assert result.unrounded_fill_price == Decimal("100.1029754")
    assert result.fill_price == Decimal("100.1029754")


def test_spread_and_slippage_are_separate_adverse_components() -> None:
    assumptions = ExecutionAssumptions(
        total_spread_rate=Decimal("0.02"),
        adverse_slippage_rate=Decimal("0.03"),
    )
    buy = calculate_execution_price(
        reference_price=Decimal("100"),
        side=TradeSide.BUY,
        assumptions=assumptions,
        price_tick=Decimal("0.01"),
    )
    sell = calculate_execution_price(
        reference_price=Decimal("100"),
        side=TradeSide.SELL,
        assumptions=assumptions,
        price_tick=Decimal("0.01"),
    )

    assert buy.unit_spread_adjustment == Decimal("1.00")
    assert buy.unit_slippage_adjustment == Decimal("3.00")
    assert buy.fill_price == Decimal("104.00")
    assert sell.fill_price == Decimal("96.00")


def test_buy_tick_rounds_up_and_sell_tick_rounds_down() -> None:
    assert round_buy_price_up(Decimal("100.101"), Decimal("0.01")) == Decimal("100.11")
    assert round_sell_price_down(Decimal("100.109"), Decimal("0.01")) == Decimal("100.10")


def test_quantity_step_always_rounds_down() -> None:
    assert round_quantity_down(Decimal("1.239"), Decimal("0.01")) == Decimal("1.23")


def test_quote_fee_is_separate_and_exact() -> None:
    fee = calculate_quote_fee(
        quantity=Decimal("1.234"),
        fill_price=Decimal("100.15"),
        fee_rate=Decimal("0.0010"),
    )

    assert fee == Decimal("0.12358510")
