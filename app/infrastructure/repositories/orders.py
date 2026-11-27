"""Pending simulated-order identity, status and recovery repository."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.domain.models.configuration import OperatingMode
from app.domain.models.intents import (
    IntentStatus,
    RiskDecisionOutcome,
    RiskDecisionPhase,
    TradeSide,
)
from app.domain.models.market_data import InstrumentId
from app.domain.models.orders import (
    ExecutionTiming,
    OrderStatus,
    OrderType,
    SimulatedOrder,
)
from app.domain.value_objects.identifiers import (
    ConfigurationId,
    IntentId,
    OrderId,
    PortfolioId,
    RiskDecisionId,
)
from app.domain.value_objects.time import ensure_utc
from app.infrastructure.database.mappings.decisions_execution import (
    OrderRow,
    RiskDecisionRow,
    TradeIntentRow,
)
from app.infrastructure.database.mappings.reference_configuration import InstrumentRow


class OrderPersistenceError(RuntimeError):
    """Base failure for an unsafe simulated-order persistence operation."""


class OrderNotFoundError(OrderPersistenceError):
    """Raised when a requested simulated order does not exist."""


class OrderIdentityConflictError(OrderPersistenceError):
    """Raised when a stable identity has different immutable terms."""


class SqlAlchemyOrderRepository:
    """Persist and recover Phase 9 order identity and status only."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add_or_get(self, order: SimulatedOrder) -> SimulatedOrder:
        """Insert a pending order once or verify the identical replay."""
        if order.status is not OrderStatus.PENDING:
            raise OrderPersistenceError("only a pending order can be initially persisted")
        instrument_id = self._validate_references(order)
        statement = (
            insert(OrderRow)
            .values(
                id=order.order_id.value,
                client_order_id=order.client_order_id,
                trade_intent_id=order.approved_intent_id.value,
                initial_risk_decision_id=order.initial_risk_decision_id.value,
                final_risk_decision_id=None,
                configuration_snapshot_id=order.configuration_id.value,
                portfolio_id=order.portfolio_id.value,
                instrument_id=instrument_id,
                order_type=order.order_type.value.upper(),
                simulation_mode=order.simulation_mode.value.upper(),
                side=order.side.value.upper(),
                requested_quantity=order.requested_quantity,
                final_quantity=None,
                due_open_time=order.due_opening_timestamp,
                status=order.status.value.upper(),
                fee_rate=order.fee_rate,
                spread_rate=order.spread_rate,
                slippage_rate=order.slippage_rate,
                execution_timing=order.execution_timing.value.upper(),
                failure_code=None,
                failure_summary=None,
                created_at=order.created_at,
                status_updated_at=order.status_updated_at,
            )
            .on_conflict_do_nothing()
        )
        self._session.execute(statement)
        row = self._session.scalar(
            select(OrderRow).where(OrderRow.trade_intent_id == order.approved_intent_id.value)
        )
        if row is None:
            client_collision = self._session.scalar(
                select(OrderRow).where(OrderRow.client_order_id == order.client_order_id)
            )
            if client_collision is not None:
                raise OrderIdentityConflictError(
                    "client order identifier belongs to a different approved intent"
                )
            raise OrderPersistenceError("order insert did not produce a readable row")
        restored = self._to_domain(row)
        if restored != order:
            raise OrderIdentityConflictError(
                "approved intent already has an order with different immutable terms"
            )
        return restored

    def get(self, order_id: OrderId) -> SimulatedOrder:
        """Recover one order by its stable domain identity."""
        row = self._session.get(OrderRow, order_id.value)
        if row is None:
            raise OrderNotFoundError("simulated order does not exist")
        return self._to_domain(row)

    def get_by_approved_intent(self, intent_id: IntentId) -> SimulatedOrder | None:
        """Recover the sole order belonging to an approved intent."""
        row = self._session.scalar(
            select(OrderRow).where(OrderRow.trade_intent_id == intent_id.value)
        )
        return None if row is None else self._to_domain(row)

    def get_by_client_order_id(self, client_order_id: str) -> SimulatedOrder | None:
        """Recover by the application idempotency key."""
        if not client_order_id.strip():
            raise ValueError("client order identifier must be non-empty")
        row = self._session.scalar(
            select(OrderRow).where(OrderRow.client_order_id == client_order_id)
        )
        return None if row is None else self._to_domain(row)

    def list_due(self, as_of: datetime, *, for_update: bool = False) -> tuple[SimulatedOrder, ...]:
        """Return pending/due orders whose exact open boundary has arrived."""
        checked_as_of = ensure_utc(as_of, "due-order query time")
        statement = (
            select(OrderRow)
            .where(
                OrderRow.status.in_(
                    (OrderStatus.PENDING.value.upper(), OrderStatus.DUE.value.upper())
                ),
                OrderRow.due_open_time <= checked_as_of,
            )
            .order_by(OrderRow.due_open_time, OrderRow.id)
        )
        if for_update:
            statement = statement.with_for_update()
        return tuple(self._to_domain(row) for row in self._session.scalars(statement))

    def list_due_for_portfolio(
        self,
        portfolio_id: PortfolioId,
        as_of: datetime,
        *,
        for_update: bool = False,
    ) -> tuple[SimulatedOrder, ...]:
        """Return one portfolio's due work in exit-first deterministic order."""
        checked_as_of = ensure_utc(as_of, "portfolio due-order query time")
        statement = (
            select(OrderRow)
            .where(
                OrderRow.portfolio_id == portfolio_id.value,
                OrderRow.status.in_(
                    (OrderStatus.PENDING.value.upper(), OrderStatus.DUE.value.upper())
                ),
                OrderRow.due_open_time <= checked_as_of,
            )
            .order_by(
                OrderRow.due_open_time,
                OrderRow.side.desc(),
                OrderRow.instrument_id,
                OrderRow.client_order_id,
            )
        )
        if for_update:
            statement = statement.with_for_update()
        return tuple(self._to_domain(row) for row in self._session.scalars(statement))

    def update_status(self, order: SimulatedOrder) -> SimulatedOrder:
        """Persist Phase 9 due, rejected or failed projections without a fill."""
        if order.status is OrderStatus.FILLED:
            raise OrderPersistenceError("filled order persistence belongs to Phase 10")
        row = self._session.scalar(
            select(OrderRow).where(OrderRow.id == order.order_id.value).with_for_update()
        )
        if row is None:
            raise OrderNotFoundError("simulated order does not exist")
        self._verify_immutable(row, order)
        allowed = {
            OrderStatus.PENDING: {OrderStatus.DUE, OrderStatus.REJECTED, OrderStatus.FAILED},
            OrderStatus.DUE: {OrderStatus.REJECTED, OrderStatus.FAILED},
        }
        current = OrderStatus(row.status.lower())
        if current == order.status:
            return self._to_domain(row)
        if order.status not in allowed.get(current, set()):
            raise OrderPersistenceError(
                f"order cannot transition from {current.value} to {order.status.value}"
            )
        row.status = order.status.value.upper()
        row.final_risk_decision_id = (
            None
            if order.final_risk_decision_id is None
            else order.final_risk_decision_id.value
        )
        row.final_quantity = order.final_quantity
        row.failure_code = order.failure_code
        row.failure_summary = order.failure_summary
        row.status_updated_at = order.status_updated_at
        self._session.flush()
        return self._to_domain(row)

    def _validate_references(self, order: SimulatedOrder) -> UUID:
        intent = self._session.get(TradeIntentRow, order.approved_intent_id.value)
        risk = self._session.get(RiskDecisionRow, order.initial_risk_decision_id.value)
        if intent is None or risk is None:
            raise OrderPersistenceError("approved intent and initial risk decision must exist")
        instrument = self._session.get(InstrumentRow, intent.instrument_id)
        if instrument is None:
            raise OrderPersistenceError("approved intent instrument does not exist")
        if (
            intent.current_status != IntentStatus.APPROVED.value.upper()
            or intent.side != order.side.value.upper()
            or intent.configuration_snapshot_id != order.configuration_id.value
            or InstrumentId.parse(instrument.canonical_symbol) != order.instrument
            or risk.trade_intent_id != order.approved_intent_id.value
            or risk.decision_phase != RiskDecisionPhase.INITIAL.value.upper()
            or risk.decision
            not in {
                RiskDecisionOutcome.APPROVED.value.upper(),
                RiskDecisionOutcome.RESIZED.value.upper(),
            }
            or risk.approved_quantity != order.requested_quantity
            or risk.portfolio_id != order.portfolio_id.value
        ):
            raise OrderPersistenceError(
                "order does not match its approved intent and risk decision"
            )
        return intent.instrument_id

    def _verify_immutable(self, row: OrderRow, order: SimulatedOrder) -> None:
        instrument = self._session.get(InstrumentRow, row.instrument_id)
        if instrument is None:
            raise OrderPersistenceError("order instrument does not exist")
        immutable_matches = (
            row.client_order_id == order.client_order_id
            and row.trade_intent_id == order.approved_intent_id.value
            and row.initial_risk_decision_id == order.initial_risk_decision_id.value
            and row.configuration_snapshot_id == order.configuration_id.value
            and row.portfolio_id == order.portfolio_id.value
            and InstrumentId.parse(instrument.canonical_symbol) == order.instrument
            and row.order_type == order.order_type.value.upper()
            and row.simulation_mode == order.simulation_mode.value.upper()
            and row.side == order.side.value.upper()
            and row.requested_quantity == order.requested_quantity
            and row.due_open_time == order.due_opening_timestamp
            and row.fee_rate == order.fee_rate
            and row.spread_rate == order.spread_rate
            and row.slippage_rate == order.slippage_rate
            and row.execution_timing == order.execution_timing.value.upper()
            and row.created_at == order.created_at
        )
        if not immutable_matches:
            raise OrderIdentityConflictError("order immutable terms do not match persistence")

    def _to_domain(self, row: OrderRow) -> SimulatedOrder:
        instrument = self._session.get(InstrumentRow, row.instrument_id)
        if instrument is None:
            raise OrderPersistenceError("order instrument does not exist")
        return SimulatedOrder(
            order_id=OrderId(row.id),
            approved_intent_id=IntentId(row.trade_intent_id),
            initial_risk_decision_id=RiskDecisionId(row.initial_risk_decision_id),
            client_order_id=row.client_order_id,
            configuration_id=ConfigurationId(row.configuration_snapshot_id),
            portfolio_id=PortfolioId(row.portfolio_id),
            instrument=InstrumentId.parse(instrument.canonical_symbol),
            side=TradeSide(row.side.lower()),
            requested_quantity=row.requested_quantity,
            due_opening_timestamp=row.due_open_time,
            simulation_mode=OperatingMode(row.simulation_mode.lower()),
            fee_rate=row.fee_rate,
            spread_rate=row.spread_rate,
            slippage_rate=row.slippage_rate,
            created_at=row.created_at,
            status_updated_at=row.status_updated_at,
            status=OrderStatus(row.status.lower()),
            final_risk_decision_id=(
                None
                if row.final_risk_decision_id is None
                else RiskDecisionId(row.final_risk_decision_id)
            ),
            final_quantity=row.final_quantity,
            failure_code=row.failure_code,
            failure_summary=row.failure_summary,
            order_type=OrderType(row.order_type.lower()),
            execution_timing=ExecutionTiming(row.execution_timing.lower()),
        )
