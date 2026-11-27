"""Stable identity and positive whole-candle scheduling tests."""

from datetime import timedelta
from decimal import Decimal
from typing import Any, cast

import pytest

from app.domain.models.configuration import ExecutionAssumptions
from app.domain.value_objects.identifiers import IntentId
from app.domain.value_objects.time import CandleInterval
from app.execution.scheduling import due_opening_timestamp
from app.execution.simulator import SimulatedExecutionSimulator
from tests.unit.execution.conftest import (
    DUE_OPEN,
    PORTFOLIO_ID,
    RISK_ID,
    SIGNAL_CLOSE,
    build_intent,
)


def test_default_assumptions_and_next_open_delay() -> None:
    assumptions = ExecutionAssumptions()
    order = SimulatedExecutionSimulator().schedule_order(
        build_intent(),
        initial_risk_decision_id=RISK_ID,
        portfolio_id=PORTFOLIO_ID,
        signal_close_timestamp=SIGNAL_CLOSE,
    )

    assert assumptions.fee_rate == Decimal("0.0010")
    assert assumptions.spread_rate == Decimal("0.0002")
    assert assumptions.slippage_rate == Decimal("0.0001")
    assert assumptions.delay == 1
    assert order.due_opening_timestamp == DUE_OPEN


def test_configurable_positive_whole_candle_delay() -> None:
    assumptions = ExecutionAssumptions(execution_delay_intervals=3)
    order = SimulatedExecutionSimulator().schedule_order(
        build_intent(),
        initial_risk_decision_id=RISK_ID,
        portfolio_id=PORTFOLIO_ID,
        signal_close_timestamp=SIGNAL_CLOSE,
        assumptions=assumptions,
    )

    assert order.due_opening_timestamp == SIGNAL_CLOSE + timedelta(minutes=30)


@pytest.mark.parametrize("delay", [0, -1, True])
def test_zero_negative_and_non_integer_delay_are_invalid(delay: int) -> None:
    with pytest.raises(ValueError, match="delay"):
        ExecutionAssumptions(execution_delay_intervals=delay)


def test_scheduling_helper_rejects_zero_delay() -> None:
    with pytest.raises(ValueError, match="positive whole-candle"):
        due_opening_timestamp(
            signal_close_timestamp=SIGNAL_CLOSE,
            interval=CandleInterval.FIFTEEN_MINUTES,
            delay=0,
        )


def test_client_order_id_and_order_id_are_stable_on_duplicate_schedule() -> None:
    simulator = SimulatedExecutionSimulator()
    arguments = {
        "initial_risk_decision_id": RISK_ID,
        "portfolio_id": PORTFOLIO_ID,
        "signal_close_timestamp": SIGNAL_CLOSE,
    }

    first = simulator.schedule_order(build_intent(), **cast(Any, arguments))
    duplicate = simulator.schedule_order(build_intent(), **cast(Any, arguments))

    assert duplicate == first
    assert duplicate.client_order_id == first.client_order_id
    assert duplicate.client_order_id.startswith("sim-v1-")


def test_distinct_approved_intents_have_distinct_order_identities() -> None:
    simulator = SimulatedExecutionSimulator()
    second_id = IntentId.from_string("92000000-0000-4000-8000-000000000002")
    first = simulator.schedule_order(
        build_intent(),
        initial_risk_decision_id=RISK_ID,
        portfolio_id=PORTFOLIO_ID,
        signal_close_timestamp=SIGNAL_CLOSE,
    )
    second = simulator.schedule_order(
        build_intent(intent_id=second_id),
        initial_risk_decision_id=RISK_ID,
        portfolio_id=PORTFOLIO_ID,
        signal_close_timestamp=SIGNAL_CLOSE,
    )

    assert first.order_id != second.order_id
    assert first.client_order_id != second.client_order_id


def test_binary_floating_point_assumptions_are_rejected() -> None:
    with pytest.raises(TypeError, match="Decimal"):
        ExecutionAssumptions(fee_rate=0.001)  # type: ignore[arg-type]
