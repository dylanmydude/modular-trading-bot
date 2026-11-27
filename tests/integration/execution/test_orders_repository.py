"""PostgreSQL order idempotency, due query and recovery tests."""

from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.domain.models.orders import OrderStatus, SimulatedOrder
from app.execution.simulator import SimulatedExecutionSimulator
from app.infrastructure.database.mappings.decisions_execution import OrderRow
from app.infrastructure.repositories.orders import (
    OrderIdentityConflictError,
    OrderPersistenceError,
    SqlAlchemyOrderRepository,
)
from tests.integration.execution.conftest import (
    SIGNAL_CLOSE,
    approved_intent,
    portfolio_id,
    risk_id,
)


def build_order() -> SimulatedOrder:
    return SimulatedExecutionSimulator().schedule_order(
        approved_intent(),
        initial_risk_decision_id=risk_id(),
        portfolio_id=portfolio_id(),
        signal_close_timestamp=SIGNAL_CLOSE,
    )


def test_persist_recover_and_duplicate_schedule_are_idempotent(
    db_session: Session, seeded_order_context: None
) -> None:
    repository = SqlAlchemyOrderRepository(db_session)
    order = build_order()

    first = repository.add_or_get(order)
    duplicate = repository.add_or_get(build_order())
    db_session.expire_all()
    recovered = repository.get(order.order_id)
    count = db_session.scalar(select(func.count()).select_from(OrderRow))

    assert first == order
    assert duplicate == order
    assert recovered == order
    assert count == 1
    assert repository.get_by_approved_intent(order.approved_intent_id) == order
    assert repository.get_by_client_order_id(order.client_order_id) == order


def test_conflicting_duplicate_schedule_is_rejected(
    db_session: Session, seeded_order_context: None
) -> None:
    repository = SqlAlchemyOrderRepository(db_session)
    order = build_order()
    repository.add_or_get(order)
    changed = replace(
        order,
        due_opening_timestamp=order.due_opening_timestamp + timedelta(minutes=15),
    )

    with pytest.raises(OrderIdentityConflictError, match="different immutable terms"):
        repository.add_or_get(changed)


def test_due_query_returns_order_at_exact_boundary(
    db_session: Session, seeded_order_context: None
) -> None:
    repository = SqlAlchemyOrderRepository(db_session)
    order = repository.add_or_get(build_order())

    assert repository.list_due(order.due_opening_timestamp - timedelta(microseconds=1)) == ()
    assert repository.list_due(order.due_opening_timestamp) == (order,)


@pytest.mark.parametrize("terminal_status", [OrderStatus.REJECTED, OrderStatus.FAILED])
def test_rejected_and_failed_statuses_recover_without_a_fill(
    db_session: Session,
    seeded_order_context: None,
    terminal_status: OrderStatus,
) -> None:
    repository = SqlAlchemyOrderRepository(db_session)
    order = repository.add_or_get(build_order())
    code = "EXECUTION_TEST_FAILURE" if terminal_status is OrderStatus.FAILED else None
    terminal = replace(
        order,
        status=terminal_status,
        failure_code=code,
        failure_summary=code or "EXECUTION_TEST_REJECTION",
        status_updated_at=order.due_opening_timestamp,
    )

    saved = repository.update_status(terminal)
    db_session.expire_all()

    assert repository.get(order.order_id) == saved
    assert repository.get(order.order_id).status is terminal_status


def test_filled_status_persistence_is_deferred_to_phase_10(
    db_session: Session, seeded_order_context: None
) -> None:
    repository = SqlAlchemyOrderRepository(db_session)
    order = repository.add_or_get(build_order())
    filled = replace(
        order,
        status=OrderStatus.FILLED,
        final_quantity=order.requested_quantity,
        final_risk_decision_id=order.initial_risk_decision_id,
        status_updated_at=order.due_opening_timestamp,
    )

    with pytest.raises(OrderPersistenceError, match="Phase 10"):
        repository.update_status(filled)
