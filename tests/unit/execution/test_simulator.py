"""Open-only complete-fill simulator tests."""

from dataclasses import fields, replace
from datetime import timedelta
from decimal import Decimal
from typing import Any, cast

import pytest

from app.application.ports.execution import ExecutionOutcome
from app.domain.models.configuration import ExecutionAssumptions
from app.domain.models.intents import TradeSide
from app.domain.models.orders import OrderStatus, SimulatedOrder
from app.domain.value_objects.identifiers import PortfolioId, RiskDecisionId
from app.execution.rationale_codes import ExecutionRationaleCode
from app.execution.simulator import SimulatedExecutionSimulator
from tests.unit.execution.conftest import (
    DUE_OPEN,
    SIGNAL_CLOSE,
    build_completed_candle,
    build_completed_event,
    build_intent,
    build_open,
    build_rules,
)


def test_success_is_one_complete_rounded_fill(
    simulator: SimulatedExecutionSimulator,
    pending_order: SimulatedOrder,
    assumptions: ExecutionAssumptions,
) -> None:
    result = simulator.execute_due_order(
        pending_order,
        build_open(),
        assumptions,
        build_rules(),
    )

    assert result.outcome is ExecutionOutcome.FILLED
    assert result.order.status is OrderStatus.FILLED
    assert result.fill is not None
    assert result.fill.quantity == Decimal("1.234")
    assert result.order.final_quantity == result.fill.quantity
    assert result.fill.reference_open_price == Decimal("100.123")
    assert result.fill.price == Decimal("100.15")
    assert result.fill.notional == Decimal("123.58510")
    assert result.fill.fee == Decimal("0.12358510")
    assert result.fill.fee_asset == "USDT"
    assert result.failure_code is None


def test_complete_fill_records_spread_and_slippage_separately(
    simulator: SimulatedExecutionSimulator,
    pending_order: SimulatedOrder,
    assumptions: ExecutionAssumptions,
) -> None:
    result = simulator.execute_due_order(
        pending_order,
        build_open(reference_price=Decimal("100")),
        assumptions,
        build_rules(),
    )

    assert result.fill is not None
    assert result.fill.spread_amount == Decimal("0.0123400")
    assert result.fill.slippage_amount == Decimal("0.0123400")


def test_sell_execution_uses_adverse_price_and_sell_tick(
    simulator: SimulatedExecutionSimulator,
    pending_order: SimulatedOrder,
    assumptions: ExecutionAssumptions,
) -> None:
    sell_order = replace(pending_order, side=TradeSide.SELL)
    result = simulator.execute_due_order(
        sell_order,
        build_open(),
        assumptions,
        build_rules(),
    )

    assert result.fill is not None
    assert result.fill.unrounded_price == Decimal("100.1029754")
    assert result.fill.price == Decimal("100.10")


def test_rounded_quantity_below_minimum_is_rejected_without_rounding_up(
    simulator: SimulatedExecutionSimulator,
    pending_order: SimulatedOrder,
    assumptions: ExecutionAssumptions,
) -> None:
    order = replace(pending_order, requested_quantity=Decimal("0.009"))
    result = simulator.execute_due_order(
        order,
        build_open(),
        assumptions,
        build_rules(quantity_step=Decimal("0.01"), minimum_quantity=Decimal("0.01")),
    )

    assert result.outcome is ExecutionOutcome.REJECTED
    assert result.fill is None
    assert result.order.final_quantity is None
    assert result.rationale_codes == (ExecutionRationaleCode.REJECT_MINIMUM_QUANTITY.value,)


def test_rounded_notional_below_minimum_is_rejected(
    simulator: SimulatedExecutionSimulator,
    pending_order: SimulatedOrder,
    assumptions: ExecutionAssumptions,
) -> None:
    order = replace(pending_order, requested_quantity=Decimal("0.05"))
    result = simulator.execute_due_order(
        order,
        build_open(reference_price=Decimal("100")),
        assumptions,
        build_rules(minimum_notional=Decimal("6")),
    )

    assert result.outcome is ExecutionOutcome.REJECTED
    assert result.fill is None
    assert result.rationale_codes == (ExecutionRationaleCode.REJECT_MINIMUM_NOTIONAL.value,)


def test_same_candle_execution_is_rejected(
    simulator: SimulatedExecutionSimulator,
    pending_order: SimulatedOrder,
    assumptions: ExecutionAssumptions,
) -> None:
    result = simulator.execute_due_order(
        pending_order,
        build_open(opening_timestamp=SIGNAL_CLOSE - timedelta(minutes=15)),
        assumptions,
        build_rules(),
    )

    assert result.outcome is ExecutionOutcome.REJECTED
    assert result.fill is None
    assert result.rationale_codes == (ExecutionRationaleCode.REJECT_NOT_DUE.value,)


def test_missed_due_open_fails_without_a_fill(
    simulator: SimulatedExecutionSimulator,
    pending_order: SimulatedOrder,
    assumptions: ExecutionAssumptions,
) -> None:
    result = simulator.execute_due_order(
        pending_order,
        build_open(opening_timestamp=DUE_OPEN + timedelta(minutes=15)),
        assumptions,
        build_rules(),
    )

    assert result.outcome is ExecutionOutcome.FAILED
    assert result.order.status is OrderStatus.FAILED
    assert result.fill is None
    assert result.failure_code == ExecutionRationaleCode.FAIL_MISSED_DUE_OPEN.value


def test_cost_assumption_drift_fails_without_a_fill(
    simulator: SimulatedExecutionSimulator, pending_order: SimulatedOrder
) -> None:
    changed = ExecutionAssumptions(fee_rate=Decimal("0.002"))
    result = simulator.execute_due_order(
        pending_order,
        build_open(),
        changed,
        build_rules(),
    )

    assert result.outcome is ExecutionOutcome.FAILED
    assert result.fill is None
    assert result.failure_code == ExecutionRationaleCode.FAIL_ASSUMPTION_MISMATCH.value


@pytest.mark.parametrize("forbidden", [build_completed_event(), build_completed_candle()])
def test_completed_event_and_complete_candle_are_rejected(
    simulator: SimulatedExecutionSimulator,
    pending_order: SimulatedOrder,
    assumptions: ExecutionAssumptions,
    forbidden: object,
) -> None:
    with pytest.raises(TypeError, match="ExecutableOpenEvent required"):
        simulator.execute_due_order(
            pending_order,
            cast(Any, forbidden),
            assumptions,
            build_rules(),
        )


def test_future_candle_fields_are_invisible_to_execution_event(
    simulator: SimulatedExecutionSimulator,
    pending_order: SimulatedOrder,
    assumptions: ExecutionAssumptions,
) -> None:
    event = build_open(reference_price=Decimal("101"))
    visible_fields = {field.name for field in fields(event)}

    assert visible_fields == {
        "instrument",
        "interval",
        "opening_timestamp",
        "executable_reference_open_price",
        "source_identity",
        "observation_timestamp",
    }
    assert visible_fields.isdisjoint({"high", "low", "close", "volume"})
    result = simulator.execute_due_order(pending_order, event, assumptions, build_rules())
    assert result.fill is not None
    assert result.fill.reference_open_price == Decimal("101")


def test_signal_close_is_never_used_as_executable_reference(
    simulator: SimulatedExecutionSimulator,
    pending_order: SimulatedOrder,
    assumptions: ExecutionAssumptions,
) -> None:
    result = simulator.execute_due_order(
        pending_order,
        build_open(reference_price=Decimal("250")),
        assumptions,
        build_rules(),
    )

    assert result.fill is not None
    assert result.fill.unrounded_price == Decimal("250.0500")
    assert result.fill.price == Decimal("250.05")


def test_deterministic_replay_produces_the_same_order_fill_and_checksum(
    simulator: SimulatedExecutionSimulator, assumptions: ExecutionAssumptions
) -> None:
    order_one = simulator.schedule_order(
        build_intent(),
        initial_risk_decision_id=pending_risk_id(),
        portfolio_id=pending_portfolio_id(),
        signal_close_timestamp=SIGNAL_CLOSE,
    )
    order_two = simulator.schedule_order(
        build_intent(),
        initial_risk_decision_id=pending_risk_id(),
        portfolio_id=pending_portfolio_id(),
        signal_close_timestamp=SIGNAL_CLOSE,
    )

    first = simulator.execute_due_order(order_one, build_open(), assumptions, build_rules())
    second = simulator.execute_due_order(order_two, build_open(), assumptions, build_rules())

    assert first == second
    assert first.fill is not None
    assert second.fill is not None
    assert first.fill.fill_checksum == second.fill.fill_checksum


def pending_risk_id() -> RiskDecisionId:
    from tests.unit.execution.conftest import RISK_ID

    return RISK_ID


def pending_portfolio_id() -> PortfolioId:
    from tests.unit.execution.conftest import PORTFOLIO_ID

    return PORTFOLIO_ID
