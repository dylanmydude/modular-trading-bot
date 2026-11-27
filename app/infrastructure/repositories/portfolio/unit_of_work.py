"""Atomic opening-deposit and due-fill portfolio unit of work."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from types import TracebackType
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session, SessionTransaction

from app.domain.models.intents import IntentStatus, TradeSide
from app.domain.models.market_data import InstrumentId
from app.domain.models.orders import Fill, OrderStatus, SimulatedOrder
from app.domain.models.portfolio import Balance, PortfolioSnapshot, Position, PositionStatus
from app.domain.value_objects.identifiers import (
    AuditEventId,
    ConfigurationId,
    CorrelationId,
    FillId,
    PortfolioId,
    RunId,
    SessionId,
)
from app.domain.value_objects.money import ensure_positive_decimal
from app.domain.value_objects.time import ensure_utc
from app.infrastructure.database.mappings.contexts_jobs import PaperPortfolioRow
from app.infrastructure.database.mappings.decisions_execution import OrderRow, TradeIntentRow
from app.infrastructure.database.mappings.operations_audit_reporting import (
    ApplicationEventRow,
    AuditEventRow,
)
from app.infrastructure.database.mappings.reference_configuration import InstrumentRow
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.backtesting.configuration import stop_parameters_for
from app.infrastructure.repositories.portfolio.balances import SqlAlchemyBalanceRepository
from app.infrastructure.repositories.portfolio.fills import SqlAlchemyFillRepository
from app.infrastructure.repositories.portfolio.ledger import SqlAlchemyLedgerRepository
from app.infrastructure.repositories.portfolio.positions import SqlAlchemyPositionRepository
from app.infrastructure.repositories.portfolio.snapshots import (
    SqlAlchemyPortfolioSnapshotRepository,
)
from app.portfolio.ledger import LedgerGroup, opening_deposit_group
from app.portfolio.positions import mark_position
from app.portfolio.service import PortfolioService
from app.portfolio.snapshots import build_portfolio_snapshot

APPLICATION_EVENT_NAMESPACE = UUID("b6984d26-6edb-55f3-928d-f61bc17fdaca")


class PortfolioTransactionError(RuntimeError):
    """Raised when an atomic portfolio transition is unsafe."""


@dataclass(frozen=True, slots=True)
class OpeningDepositAuthority:
    """Authenticated evidence authorising one simulated opening deposit."""

    audit_event_id: AuditEventId
    portfolio_id: PortfolioId
    amount: Decimal
    actor_type: str
    actor_id: str
    request_id: UUID
    correlation_id: CorrelationId
    idempotency_key: str
    occurred_at: datetime

    def __post_init__(self) -> None:
        ensure_positive_decimal(self.amount, "opening deposit")
        ensure_utc(self.occurred_at, "opening deposit time")
        if not self.actor_type or not self.actor_id or not self.idempotency_key:
            raise ValueError("deposit authority identity must be complete")


@dataclass(frozen=True, slots=True)
class DueFillApplication:
    """Committed-or-replayed result of one fill/accounting boundary."""

    fill: Fill
    ledger_group: LedgerGroup
    balances: tuple[Balance, ...]
    position: Position
    snapshot: PortfolioSnapshot
    duplicate_replay: bool


class SqlAlchemyPortfolioUnitOfWork:
    """Own one all-or-nothing deposit or due-fill database transaction."""

    fills: SqlAlchemyFillRepository
    ledger: SqlAlchemyLedgerRepository
    balances: SqlAlchemyBalanceRepository
    positions: SqlAlchemyPositionRepository
    snapshots: SqlAlchemyPortfolioSnapshotRepository

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory
        self._session: Session | None = None
        self._transaction: SessionTransaction | None = None
        self._service = PortfolioService()

    def __enter__(self) -> "SqlAlchemyPortfolioUnitOfWork":
        if self._session is not None:
            raise RuntimeError("portfolio unit of work cannot be re-entered")
        session = self._session_factory()
        self._session = session
        self._transaction = session.begin()
        self.fills = SqlAlchemyFillRepository(session)
        self.ledger = SqlAlchemyLedgerRepository(session)
        self.balances = SqlAlchemyBalanceRepository(session)
        self.positions = SqlAlchemyPositionRepository(session)
        self.snapshots = SqlAlchemyPortfolioSnapshotRepository(session)
        return self

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        session = self._require_session()
        transaction = self._transaction
        if transaction is None:
            raise RuntimeError("portfolio unit of work was not entered")
        try:
            if exception_type is None:
                transaction.commit()
            else:
                transaction.rollback()
        finally:
            session.close()
            self._session = None
            self._transaction = None

    def record_opening_deposit(self, authority: OpeningDepositAuthority) -> tuple[Balance, ...]:
        """Atomically persist audit authority, deposit ledger and balance cache."""
        session = self._require_session()
        portfolio = session.scalar(
            select(PaperPortfolioRow)
            .where(PaperPortfolioRow.id == authority.portfolio_id.value)
            .with_for_update()
        )
        if portfolio is None:
            raise PortfolioTransactionError("portfolio does not exist")
        group = opening_deposit_group(
            portfolio_id=authority.portfolio_id,
            quote_asset=portfolio.quote_asset,
            amount=authority.amount,
            audit_event_id=authority.audit_event_id,
            idempotency_key=authority.idempotency_key,
            occurred_at=authority.occurred_at,
        )
        existing_entries = self.ledger.list_for_portfolio(authority.portfolio_id)
        expected_keys = {entry.idempotency_key for entry in group.entries}
        existing_keys = {entry.idempotency_key for entry in existing_entries}
        if existing_entries and not expected_keys.issubset(existing_keys):
            raise PortfolioTransactionError("opening deposit is permitted only once")
        self._add_or_verify_deposit_audit(authority)
        persisted = self.ledger.add_group(group)
        if expected_keys.issubset(existing_keys):
            self._add_application_event(
                event_type="PORTFOLIO_OPENING_DEPOSIT_RECORDED",
                aggregate_type="PORTFOLIO",
                aggregate_id=authority.portfolio_id.value,
                aggregate_version=1,
                backtest_run_id=None,
                paper_session_id=None,
                configuration_id=None,
                correlation_id=authority.correlation_id.value,
                causation_id=authority.audit_event_id.value,
                payload={
                    "asset": portfolio.quote_asset,
                    "amount": format(authority.amount, "f"),
                    "ledger_group_id": str(group.group_id),
                },
                occurred_at=authority.occurred_at,
            )
            return self.balances.list(authority.portfolio_id)
        balances = self.balances.apply_entries(
            portfolio_id=authority.portfolio_id,
            entries=persisted.entries,
            updated_at=authority.occurred_at,
        )
        self._add_application_event(
            event_type="PORTFOLIO_OPENING_DEPOSIT_RECORDED",
            aggregate_type="PORTFOLIO",
            aggregate_id=authority.portfolio_id.value,
            aggregate_version=1,
            backtest_run_id=None,
            paper_session_id=None,
            configuration_id=None,
            correlation_id=authority.correlation_id.value,
            causation_id=authority.audit_event_id.value,
            payload={
                "asset": portfolio.quote_asset,
                "amount": format(authority.amount, "f"),
                "ledger_group_id": str(group.group_id),
            },
            occurred_at=authority.occurred_at,
        )
        portfolio.updated_at = authority.occurred_at
        session.flush()
        return balances

    def apply_due_fill(
        self,
        *,
        completed_order: SimulatedOrder,
        fill: Fill,
        executable_open_observation_id: UUID,
        mark_prices: Mapping[InstrumentId, Decimal] | None = None,
    ) -> DueFillApplication:
        """Persist the fill and every accounting effect in this one transaction."""
        session = self._require_session()
        if completed_order.status is not OrderStatus.FILLED:
            raise PortfolioTransactionError("due-fill application requires a filled order value")
        if fill.order_id != completed_order.order_id:
            raise PortfolioTransactionError("fill and completed order identities differ")
        observed_order = session.get(OrderRow, completed_order.order_id.value)
        if observed_order is None:
            raise PortfolioTransactionError("pending order does not exist")
        portfolio_id = PortfolioId(observed_order.portfolio_id)
        portfolio = session.scalar(
            select(PaperPortfolioRow)
            .where(PaperPortfolioRow.id == portfolio_id.value)
            .with_for_update()
        )
        if portfolio is None:
            raise PortfolioTransactionError("order portfolio does not exist")
        order_row = session.scalar(
            select(OrderRow)
            .where(OrderRow.id == completed_order.order_id.value)
            .with_for_update()
        )
        if order_row is None:
            raise PortfolioTransactionError("pending order disappeared")
        intent = session.get(TradeIntentRow, order_row.trade_intent_id)
        instrument_row = session.get(InstrumentRow, order_row.instrument_id)
        if intent is None or instrument_row is None:
            raise PortfolioTransactionError("order source intent or instrument is missing")
        instrument = InstrumentId.parse(instrument_row.canonical_symbol)
        self._validate_fill_inputs(
            completed_order=completed_order,
            fill=fill,
            order_row=order_row,
            portfolio_id=portfolio_id,
            instrument=instrument,
        )
        if order_row.status == OrderStatus.FILLED.value.upper():
            return self._replayed_fill(
                fill=fill,
                portfolio_id=portfolio_id,
            )
        if order_row.status not in {
            OrderStatus.PENDING.value.upper(),
            OrderStatus.DUE.value.upper(),
        }:
            raise PortfolioTransactionError("only a pending or due order may fill")
        active = self.positions.get_active(
            portfolio_id=portfolio_id,
            instrument_id=order_row.instrument_id,
            for_update=True,
        )
        current_balances = self.balances.list(portfolio_id, for_update=True)
        if fill.side is TradeSide.BUY:
            if intent.proposed_stop_distance is None:
                raise PortfolioTransactionError("entry fill requires strategy stop distance")
            application = self._service.apply_buy_fill(
                portfolio_id=portfolio_id,
                order_id=fill.order_id,
                fill=fill,
                balances=current_balances,
                positions=() if active is None else (active,),
                stop_distance=intent.proposed_stop_distance,
                stop_parameters=stop_parameters_for(
                    self._require_session(), ConfigurationId(intent.configuration_snapshot_id)
                ),
            )
        else:
            if active is None:
                raise PortfolioTransactionError("sell fill requires one active long position")
            entry_fill = self.fills.get(active.entry_fill_id)
            application = self._service.apply_sell_fill(
                portfolio_id=portfolio_id,
                order_id=fill.order_id,
                fill=fill,
                balances=current_balances,
                position=active,
                entry_fee=entry_fill.fee,
            )
        persisted_fill = self.fills.add_or_get(
            fill=fill,
            portfolio_id=portfolio_id,
            instrument_id=order_row.instrument_id,
            executable_open_observation_id=executable_open_observation_id,
        )
        persisted_group = self.ledger.add_group(application.ledger_group)
        balances = self.balances.apply_entries(
            portfolio_id=portfolio_id,
            entries=persisted_group.entries,
            updated_at=fill.filled_at,
        )
        position = (
            self.positions.add_open(application.position, instrument_id=order_row.instrument_id)
            if fill.side is TradeSide.BUY
            else self.positions.save_closed(application.position)
        )
        final_risk_decision_id = completed_order.final_risk_decision_id
        if final_risk_decision_id is None:
            raise PortfolioTransactionError("filled order requires final risk decision")
        order_row.final_risk_decision_id = final_risk_decision_id.value
        order_row.final_quantity = fill.quantity
        order_row.status = OrderStatus.FILLED.value.upper()
        order_row.failure_code = None
        order_row.failure_summary = None
        order_row.status_updated_at = fill.filled_at
        intent.current_status = IntentStatus.EXECUTED.value.upper()
        intent.status_updated_at = fill.filled_at
        portfolio.updated_at = fill.filled_at
        self._add_application_event(
            event_type="SIMULATED_FILL_APPLIED",
            aggregate_type="ORDER",
            aggregate_id=fill.order_id.value,
            aggregate_version=1,
            backtest_run_id=intent.backtest_run_id,
            paper_session_id=intent.paper_session_id,
            configuration_id=order_row.configuration_snapshot_id,
            correlation_id=fill.fill_id.value,
            causation_id=fill.fill_id.value,
            payload={
                "fill_id": str(fill.fill_id),
                "side": fill.side.value,
                "quantity": format(fill.quantity, "f"),
                "price": format(fill.price, "f"),
                "fee": format(fill.fee, "f"),
                "ledger_group_id": str(persisted_group.group_id),
                "position_id": str(position.position_id),
            },
            occurred_at=fill.filled_at,
        )
        session.flush()
        snapshot = self._value_and_persist_snapshot(
            portfolio_id=portfolio_id,
            intent=intent,
            balances=balances,
            fill=fill,
            mark_prices=mark_prices,
        )
        session.flush()
        return DueFillApplication(
            fill=persisted_fill,
            ledger_group=persisted_group,
            balances=balances,
            position=position,
            snapshot=snapshot,
            duplicate_replay=False,
        )

    def _replayed_fill(
        self,
        *,
        fill: Fill,
        portfolio_id: PortfolioId,
    ) -> DueFillApplication:
        existing = self.fills.get_by_order(fill.order_id)
        if existing != fill:
            raise PortfolioTransactionError("filled order replay has different fill facts")
        entries = self.ledger.list_for_fill(fill.fill_id)
        if not entries:
            raise PortfolioTransactionError("filled order has no accounting ledger group")
        group = LedgerGroup(
            group_id=entries[0].group_id,
            portfolio_id=portfolio_id,
            entries=entries,
        )
        balances = self.balances.list(portfolio_id)
        positions = self.positions.list(portfolio_id)
        matching = tuple(
            position
            for position in positions
            if position.entry_fill_id == fill.fill_id or position.exit_fill_id == fill.fill_id
        )
        if len(matching) != 1:
            raise PortfolioTransactionError("fill replay cannot identify its position")
        ledger_cut = max(
            (entry.ledger_sequence or 0 for entry in entries),
            default=0,
        )
        snapshot = self.snapshots.get_for_boundary(
            portfolio_id=portfolio_id,
            as_of=fill.filled_at,
            last_ledger_sequence=ledger_cut,
            balances=balances,
            positions=positions,
        )
        return DueFillApplication(
            fill=fill,
            ledger_group=group,
            balances=balances,
            position=matching[0],
            snapshot=snapshot,
            duplicate_replay=True,
        )

    def _value_and_persist_snapshot(
        self,
        *,
        portfolio_id: PortfolioId,
        intent: TradeIntentRow,
        balances: tuple[Balance, ...],
        fill: Fill,
        mark_prices: Mapping[InstrumentId, Decimal] | None,
    ) -> PortfolioSnapshot:
        prices = dict(mark_prices or {})
        prices.setdefault(fill.instrument, fill.price)
        positions = self.positions.list(portfolio_id)
        entry_fees: dict[FillId, Decimal] = {}
        marked_positions: list[Position] = []
        for position in positions:
            entry_fee = self.fills.get(position.entry_fill_id).fee
            entry_fees[position.entry_fill_id] = entry_fee
            if position.status is PositionStatus.CLOSED:
                marked_positions.append(position)
                continue
            if position.instrument not in prices:
                raise PortfolioTransactionError("snapshot mark is missing for an open position")
            marked = mark_position(
                position=position,
                mark_price=prices[position.instrument],
                entry_fee=entry_fee,
                valued_at=fill.filled_at,
            )
            marked_positions.append(
                self.positions.update_valuation(marked, updated_at=fill.filled_at)
            )
        ledger_entries = self.ledger.list_for_portfolio(portfolio_id)
        last_sequence = max(
            (entry.ledger_sequence or 0 for entry in ledger_entries),
            default=0,
        )
        context_id: RunId | SessionId
        if intent.backtest_run_id is not None:
            context_id = RunId(intent.backtest_run_id)
        elif intent.paper_session_id is not None:
            context_id = SessionId(intent.paper_session_id)
        else:
            raise PortfolioTransactionError("fill intent has no run or session context")
        snapshot = build_portfolio_snapshot(
            portfolio_id=portfolio_id,
            context_id=context_id,
            configuration_id=completed_configuration(intent),
            quote_asset="USDT",
            balances=balances,
            positions=tuple(marked_positions),
            fills=self.fills.list_for_portfolio(portfolio_id),
            mark_prices=prices,
            entry_fees=entry_fees,
            as_of=fill.filled_at,
            last_ledger_sequence=last_sequence,
        )
        return self.snapshots.add_or_get(snapshot)

    @staticmethod
    def _validate_fill_inputs(
        *,
        completed_order: SimulatedOrder,
        fill: Fill,
        order_row: OrderRow,
        portfolio_id: PortfolioId,
        instrument: InstrumentId,
    ) -> None:
        if (
            completed_order.portfolio_id != portfolio_id
            or completed_order.instrument != instrument
            or fill.instrument != instrument
            or fill.configuration_id.value != order_row.configuration_snapshot_id
            or fill.side.value.upper() != order_row.side
            or fill.quantity != completed_order.final_quantity
            or fill.fee_asset != instrument.quote_asset
        ):
            raise PortfolioTransactionError("fill does not match persisted order authority")
        if completed_order.final_risk_decision_id is None:
            raise PortfolioTransactionError("filled order requires final risk decision")

    def _add_or_verify_deposit_audit(self, authority: OpeningDepositAuthority) -> None:
        session = self._require_session()
        existing = session.get(AuditEventRow, authority.audit_event_id.value)
        after_state = {"opening_quote_balance": format(authority.amount, "f")}
        if existing is not None:
            if (
                existing.event_type != "PORTFOLIO_OPENING_DEPOSIT"
                or existing.actor_type != authority.actor_type
                or existing.actor_id != authority.actor_id
                or existing.idempotency_key != authority.idempotency_key
                or existing.target_id != authority.portfolio_id.value
                or existing.after_state != after_state
            ):
                raise PortfolioTransactionError("deposit audit identity conflicts")
            return
        session.add(
            AuditEventRow(
                id=authority.audit_event_id.value,
                event_type="PORTFOLIO_OPENING_DEPOSIT",
                actor_type=authority.actor_type,
                actor_id=authority.actor_id,
                request_id=authority.request_id,
                correlation_id=authority.correlation_id.value,
                idempotency_key=authority.idempotency_key,
                target_type="PORTFOLIO",
                target_id=authority.portfolio_id.value,
                outcome="SUCCEEDED",
                reason_code="OPENING_DEPOSIT_AUTHORISED",
                before_state={"opening_quote_balance": "0"},
                after_state=after_state,
                metadata_payload={"asset": "USDT"},
                source_address_hash=None,
                occurred_at=authority.occurred_at,
            )
        )
        session.flush()

    def _add_application_event(
        self,
        *,
        event_type: str,
        aggregate_type: str,
        aggregate_id: UUID,
        aggregate_version: int,
        backtest_run_id: UUID | None,
        paper_session_id: UUID | None,
        configuration_id: UUID | None,
        correlation_id: UUID,
        causation_id: UUID,
        payload: dict[str, object],
        occurred_at: datetime,
    ) -> None:
        session = self._require_session()
        event_id = uuid5(
            APPLICATION_EVENT_NAMESPACE,
            f"{aggregate_type}:{aggregate_id}:{event_type}:{causation_id}",
        )
        existing = session.get(ApplicationEventRow, event_id)
        if existing is not None:
            if existing.payload != payload:
                raise PortfolioTransactionError("application event identity conflicts")
            return
        session.add(
            ApplicationEventRow(
                id=event_id,
                event_type=event_type,
                event_schema_version=1,
                aggregate_type=aggregate_type,
                aggregate_id=aggregate_id,
                aggregate_version=aggregate_version,
                backtest_run_id=backtest_run_id,
                paper_session_id=paper_session_id,
                configuration_snapshot_id=configuration_id,
                correlation_id=correlation_id,
                causation_id=causation_id,
                payload=payload,
                occurred_at=occurred_at,
                recorded_at=occurred_at,
            )
        )

    def _require_session(self) -> Session:
        if self._session is None:
            raise RuntimeError("portfolio unit of work must be entered")
        return self._session


class SqlAlchemyPortfolioUnitOfWorkFactory:
    """Create fresh atomic portfolio units for deposits and due fills."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    def __call__(self) -> SqlAlchemyPortfolioUnitOfWork:
        return SqlAlchemyPortfolioUnitOfWork(self._session_factory)


def completed_configuration(intent: TradeIntentRow) -> ConfigurationId:
    return ConfigurationId(intent.configuration_snapshot_id)
