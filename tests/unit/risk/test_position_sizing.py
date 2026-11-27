"""Exact boundaries for authoritative conservative position sizing."""

from decimal import Decimal

import pytest

from app.risk.position_sizing import (
    PositionSizingInputs,
    PositionSizingResult,
    calculate_entry_position_size,
)
from app.risk.rationale_codes import RiskRationaleCode
from tests.fixtures.risk.builders import build_rules


def _size(
    *,
    equity: Decimal = Decimal("10000"),
    balance: Decimal = Decimal("10000"),
    stop: Decimal = Decimal("100"),
    price: Decimal = Decimal("100"),
    fee: Decimal = Decimal(0),
    minimum_quantity: Decimal = Decimal("0.001"),
    quantity_step: Decimal = Decimal("0.001"),
    minimum_notional: Decimal = Decimal(0),
) -> PositionSizingResult:
    return calculate_entry_position_size(
        PositionSizingInputs(
            current_equity=equity,
            available_quote_balance=balance,
            stop_distance=stop,
            estimated_buy_fill_price=price,
            fee_rate=fee,
            instrument_rules=build_rules(
                minimum_quantity=minimum_quantity,
                quantity_step=quantity_step,
                minimum_notional=minimum_notional,
            ),
        )
    )


def test_risk_per_trade_term_limits_quantity_independently() -> None:
    result = _size(stop=Decimal("100"), price=Decimal("100"))

    assert result.risk_quantity == Decimal("0.5")
    assert result.approved_quantity == Decimal("0.500")
    assert result.limiting_codes == (RiskRationaleCode.LIMIT_RISK_PER_TRADE,)


def test_maximum_notional_term_limits_quantity_independently() -> None:
    result = _size(stop=Decimal("1"), price=Decimal("1000"))

    assert result.notional_quantity == Decimal("2.00")
    assert result.approved_quantity == Decimal("2.000")
    assert result.limiting_codes == (RiskRationaleCode.LIMIT_MAXIMUM_NOTIONAL,)


def test_available_balance_after_fee_limits_quantity_independently() -> None:
    result = _size(
        stop=Decimal("1"),
        price=Decimal("100"),
        balance=Decimal("100"),
        fee=Decimal("0.001"),
    )

    assert result.affordable_quantity is not None
    assert result.approved_quantity == Decimal("0.999")
    assert result.limiting_codes == (RiskRationaleCode.LIMIT_AVAILABLE_BALANCE,)
    assert result.approved_quantity * Decimal("100.100") <= Decimal("100")


def test_equal_risk_and_notional_terms_retain_both_rationales() -> None:
    result = _size(stop=Decimal("25"), price=Decimal("1000"))

    assert result.risk_quantity == result.notional_quantity == Decimal("2")
    assert result.approved_quantity == Decimal("2.000")
    assert result.limiting_codes == (
        RiskRationaleCode.LIMIT_RISK_PER_TRADE,
        RiskRationaleCode.LIMIT_MAXIMUM_NOTIONAL,
    )


def test_all_three_equal_terms_retain_all_rationales() -> None:
    result = _size(
        stop=Decimal("25"),
        price=Decimal("1000"),
        balance=Decimal("2002"),
        fee=Decimal("0.001"),
    )

    assert result.risk_quantity == result.notional_quantity == result.affordable_quantity
    assert result.approved_quantity == Decimal("2.000")
    assert result.limiting_codes == (
        RiskRationaleCode.LIMIT_RISK_PER_TRADE,
        RiskRationaleCode.LIMIT_MAXIMUM_NOTIONAL,
        RiskRationaleCode.LIMIT_AVAILABLE_BALANCE,
    )


def test_quantity_is_rounded_down_to_step_without_rounding_up() -> None:
    result = _size(
        stop=Decimal("1"),
        price=Decimal("100"),
        balance=Decimal("123.999"),
        quantity_step=Decimal("0.001"),
    )

    assert result.unrounded_quantity == Decimal("1.23999")
    assert result.rounded_quantity == Decimal("1.239")
    assert result.rounded_quantity < result.unrounded_quantity


def test_minimum_quantity_is_rejected_after_rounding() -> None:
    result = _size(
        equity=Decimal("1000"),
        stop=Decimal("1"),
        price=Decimal("100"),
        balance=Decimal("0.95"),
        minimum_quantity=Decimal("0.010"),
        quantity_step=Decimal("0.001"),
    )

    assert result.rounded_quantity == Decimal("0.009")
    assert result.approved_quantity is None
    assert RiskRationaleCode.REJECT_MINIMUM_QUANTITY in result.rejection_codes


def test_minimum_notional_is_rejected_without_enlarging_quantity() -> None:
    result = _size(
        equity=Decimal("1000"),
        stop=Decimal("1"),
        price=Decimal("100"),
        balance=Decimal("5"),
        minimum_notional=Decimal("10"),
    )

    assert result.rounded_quantity == Decimal("0.050")
    assert result.estimated_notional == Decimal("5.000")
    assert result.approved_quantity is None
    assert RiskRationaleCode.REJECT_MINIMUM_NOTIONAL in result.rejection_codes


@pytest.mark.parametrize("stop", [Decimal(0), Decimal("-0.01")])
def test_non_positive_stop_is_rejected(stop: Decimal) -> None:
    result = _size(stop=stop)

    assert result.approved_quantity is None
    assert result.rounded_quantity == 0
    assert result.rejection_codes == (RiskRationaleCode.REJECT_NON_POSITIVE_STOP,)


def test_insufficient_balance_is_rejected() -> None:
    result = _size(
        balance=Decimal(0),
        minimum_quantity=Decimal(0),
        minimum_notional=Decimal(0),
    )

    assert result.approved_quantity is None
    assert result.rejection_codes == (RiskRationaleCode.REJECT_INSUFFICIENT_BALANCE,)
