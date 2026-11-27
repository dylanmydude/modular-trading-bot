"""Long-only position projection and fill-based reconstruction repository."""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.models.market_data import InstrumentId
from app.domain.models.portfolio import Position, PositionStatus
from app.domain.value_objects.identifiers import (
    ConfigurationId,
    FillId,
    PortfolioId,
    PositionId,
)
from app.infrastructure.database.mappings.accounting import PositionRow
from app.infrastructure.database.mappings.decisions_execution import (
    FillRow,
    OrderRow,
    TradeIntentRow,
)
from app.infrastructure.database.mappings.operations_audit_reporting import ApplicationEventRow
from app.infrastructure.database.mappings.reference_configuration import InstrumentRow
from app.infrastructure.repositories.backtesting.configuration import stop_parameters_for
from app.infrastructure.repositories.portfolio.fills import SqlAlchemyFillRepository
from app.portfolio.positions import (
    close_long_position,
    count_holding_candle,
    open_long_position,
)

HOLDING_EVENT_NAMESPACE = UUID("3c51896b-1890-5a68-b301-3889cb4893a5")


class PositionProjectionError(RuntimeError):
    """Raised when a position projection violates fill-derived truth."""


class SqlAlchemyPositionRepository:
    """Persist one active long and reconstruct round trips from fills."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self._fills = SqlAlchemyFillRepository(session)

    def get_active(
        self,
        *,
        portfolio_id: PortfolioId,
        instrument_id: UUID,
        for_update: bool = False,
    ) -> Position | None:
        statement = select(PositionRow).where(
            PositionRow.portfolio_id == portfolio_id.value,
            PositionRow.instrument_id == instrument_id,
            PositionRow.status.in_(("OPEN", "EXIT_PENDING")),
        )
        if for_update:
            statement = statement.with_for_update()
        row = self._session.scalar(statement)
        return None if row is None else self._to_domain(row)

    def list(self, portfolio_id: PortfolioId) -> tuple[Position, ...]:
        rows = self._session.scalars(
            select(PositionRow)
            .where(PositionRow.portfolio_id == portfolio_id.value)
            .order_by(PositionRow.opened_at, PositionRow.id)
        )
        return tuple(self._to_domain(row) for row in rows)

    def add_open(self, position: Position, *, instrument_id: UUID) -> Position:
        if position.status is not PositionStatus.OPEN:
            raise PositionProjectionError("new position must be open")
        if position.configuration_id is None:
            raise PositionProjectionError("persisted position requires configuration identity")
        if self.get_active(
            portfolio_id=position.portfolio_id,
            instrument_id=instrument_id,
            for_update=True,
        ) is not None:
            raise PositionProjectionError("one active position already exists")
        row = PositionRow(
            id=position.position_id.value,
            portfolio_id=position.portfolio_id.value,
            instrument_id=instrument_id,
            configuration_snapshot_id=position.configuration_id.value,
            entry_fill_id=position.entry_fill_id.value,
            exit_fill_id=None,
            opened_quantity=position.original_quantity,
            quantity=position.quantity,
            average_entry_price=position.average_entry_price,
            fixed_stop_price=position.fixed_stop_price,
            fixed_target_price=position.fixed_target_price,
            initial_monetary_risk=position.monetary_risk,
            holding_candle_count=position.completed_holding_candles,
            last_counted_candle_open_time=position.last_counted_candle_open_timestamp,
            status=position.status.value.upper(),
            opened_at=position.opened_at,
            closed_at=None,
            realised_pnl=position.realised_profit_and_loss,
            unrealised_pnl=position.unrealised_profit_and_loss,
            last_valuation_at=position.last_valuation_at,
            updated_at=position.opened_at,
        )
        self._session.add(row)
        self._session.flush()
        return self._to_domain(row)

    def save_closed(self, position: Position) -> Position:
        if position.status is not PositionStatus.CLOSED:
            raise PositionProjectionError("closure projection must be closed")
        row = self._session.scalar(
            select(PositionRow)
            .where(PositionRow.id == position.position_id.value)
            .with_for_update()
        )
        if row is None:
            raise PositionProjectionError("position does not exist")
        if row.status == PositionStatus.CLOSED.value.upper():
            restored = self._to_domain(row)
            if restored != position:
                raise PositionProjectionError("closed position conflicts with existing projection")
            return restored
        if position.closed_at is None:
            raise PositionProjectionError("closed position timestamp is missing")
        row.exit_fill_id = None if position.exit_fill_id is None else position.exit_fill_id.value
        row.quantity = position.quantity
        row.status = position.status.value.upper()
        row.closed_at = position.closed_at
        row.realised_pnl = position.realised_profit_and_loss
        row.unrealised_pnl = position.unrealised_profit_and_loss
        row.last_valuation_at = position.last_valuation_at
        row.updated_at = position.closed_at
        self._session.flush()
        return self._to_domain(row)

    def update_valuation(self, position: Position, *, updated_at: datetime) -> Position:
        row = self._session.scalar(
            select(PositionRow)
            .where(PositionRow.id == position.position_id.value)
            .with_for_update()
        )
        if row is None:
            raise PositionProjectionError("position does not exist")
        row.unrealised_pnl = position.unrealised_profit_and_loss
        row.last_valuation_at = position.last_valuation_at
        row.updated_at = updated_at
        self._session.flush()
        return self._to_domain(row)

    def increment_holding(
        self,
        *,
        position_id: PositionId,
        event: CompletedCandleEvent,
        recorded_at: datetime,
    ) -> Position:
        """Advance once and append immutable evidence for exact reconstruction."""
        row = self._session.scalar(
            select(PositionRow).where(PositionRow.id == position_id.value).with_for_update()
        )
        if row is None:
            raise PositionProjectionError("position does not exist")
        current = self._to_domain(row)
        advanced = count_holding_candle(current, event)
        if advanced == current:
            return current
        row.holding_candle_count = advanced.completed_holding_candles
        row.last_counted_candle_open_time = advanced.last_counted_candle_open_timestamp
        row.updated_at = recorded_at
        context = self._context_for_entry_fill(row.entry_fill_id)
        event_key = f"{position_id}:{event.source_identity}"
        event_id = uuid5(HOLDING_EVENT_NAMESPACE, event_key)
        causation_id = uuid5(HOLDING_EVENT_NAMESPACE, event.source_identity)
        self._session.add(
            ApplicationEventRow(
                id=event_id,
                event_type="POSITION_HOLDING_CANDLE_COUNTED",
                event_schema_version=1,
                aggregate_type="POSITION",
                aggregate_id=position_id.value,
                aggregate_version=advanced.completed_holding_candles,
                backtest_run_id=context.backtest_run_id,
                paper_session_id=context.paper_session_id,
                configuration_snapshot_id=row.configuration_snapshot_id,
                correlation_id=event_id,
                causation_id=causation_id,
                payload={
                    "candle_open_timestamp": event.open_timestamp.isoformat(),
                    "completed_holding_candles": advanced.completed_holding_candles,
                },
                occurred_at=event.close_timestamp,
                recorded_at=recorded_at,
            )
        )
        self._session.flush()
        return self._to_domain(row)

    def reconstruct_from_fills(self, portfolio_id: PortfolioId) -> tuple[Position, ...]:
        """Rebuild long round trips from immutable fills, intent stop facts and events."""
        fill_rows = tuple(
            self._session.scalars(
                select(FillRow)
                .where(FillRow.portfolio_id == portfolio_id.value)
                .order_by(FillRow.fill_time, FillRow.id)
            )
        )
        positions: list[Position] = []
        active_by_instrument: dict[UUID, Position] = {}
        entry_fees: dict[FillId, Decimal] = {}
        for row in fill_rows:
            fill = self._fills.get(FillId(row.id))
            order = self._session.get(OrderRow, row.order_id)
            if order is None:
                raise PositionProjectionError("fill order does not exist")
            intent = self._session.get(TradeIntentRow, order.trade_intent_id)
            if intent is None:
                raise PositionProjectionError("fill intent does not exist")
            if row.side == "BUY":
                if row.instrument_id in active_by_instrument:
                    raise PositionProjectionError("fills imply forbidden scaling in")
                if intent.proposed_stop_distance is None:
                    raise PositionProjectionError("entry fill requires source stop distance")
                opened = open_long_position(
                    portfolio_id=portfolio_id,
                    fill=fill,
                    stop_distance=intent.proposed_stop_distance,
                    stop_parameters=stop_parameters_for(
                        self._session, ConfigurationId(intent.configuration_snapshot_id)
                    ),
                )
                positions.append(opened)
                active_by_instrument[row.instrument_id] = opened
                entry_fees[fill.fill_id] = fill.fee
            else:
                active = active_by_instrument.get(row.instrument_id)
                if active is None:
                    raise PositionProjectionError("sell fill has no active long position")
                closed = close_long_position(
                    position=active,
                    fill=fill,
                    entry_fee=entry_fees[active.entry_fill_id],
                )
                position_index = positions.index(active)
                positions[position_index] = closed
                del active_by_instrument[row.instrument_id]
        reconstructed = [self._apply_holding_events(position) for position in positions]
        return tuple(reconstructed)

    def assert_matches_fills(self, portfolio_id: PortfolioId) -> tuple[Position, ...]:
        expected = self.reconstruct_from_fills(portfolio_id)
        actual = self.list(portfolio_id)
        if actual != expected:
            raise PositionProjectionError("position projection does not match fills")
        return actual

    def _apply_holding_events(self, position: Position) -> Position:
        events = tuple(
            self._session.scalars(
                select(ApplicationEventRow)
                .where(
                    ApplicationEventRow.aggregate_type == "POSITION",
                    ApplicationEventRow.aggregate_id == position.position_id.value,
                    ApplicationEventRow.event_type == "POSITION_HOLDING_CANDLE_COUNTED",
                )
                .order_by(ApplicationEventRow.aggregate_version)
            )
        )
        result = position
        previous: datetime | None = None
        for expected_count, event in enumerate(events, start=1):
            count = event.payload.get("completed_holding_candles")
            marker_text = event.payload.get("candle_open_timestamp")
            if count != expected_count or not isinstance(marker_text, str):
                raise PositionProjectionError("holding event sequence is invalid")
            marker = datetime.fromisoformat(marker_text)
            expected_marker = result.opened_at if previous is None else previous + _interval()
            if marker != expected_marker:
                raise PositionProjectionError("holding event marker is not consecutive")
            previous = marker
        if events:
            result = replace(
                result,
                completed_holding_candles=len(events),
                last_counted_candle_open_timestamp=previous,
            )
        return result

    def _context_for_entry_fill(self, entry_fill_id: UUID) -> TradeIntentRow:
        fill = self._session.get(FillRow, entry_fill_id)
        if fill is None:
            raise PositionProjectionError("entry fill does not exist")
        order = self._session.get(OrderRow, fill.order_id)
        if order is None:
            raise PositionProjectionError("entry order does not exist")
        intent = self._session.get(TradeIntentRow, order.trade_intent_id)
        if intent is None:
            raise PositionProjectionError("entry intent does not exist")
        return intent

    def _to_domain(self, row: PositionRow) -> Position:
        instrument = self._session.get(InstrumentRow, row.instrument_id)
        if instrument is None:
            raise PositionProjectionError("position instrument does not exist")
        return Position(
            position_id=PositionId(row.id),
            portfolio_id=PortfolioId(row.portfolio_id),
            instrument=InstrumentId.parse(instrument.canonical_symbol),
            entry_fill_id=FillId(row.entry_fill_id),
            quantity=row.quantity,
            average_entry_price=row.average_entry_price,
            fixed_stop_price=row.fixed_stop_price,
            fixed_target_price=row.fixed_target_price,
            completed_holding_candles=row.holding_candle_count,
            last_counted_candle_open_timestamp=row.last_counted_candle_open_time,
            opened_at=row.opened_at,
            closed_at=row.closed_at,
            realised_profit_and_loss=row.realised_pnl,
            unrealised_profit_and_loss=row.unrealised_pnl,
            status=PositionStatus(row.status.lower()),
            configuration_id=ConfigurationId(row.configuration_snapshot_id),
            exit_fill_id=None if row.exit_fill_id is None else FillId(row.exit_fill_id),
            opened_quantity=row.opened_quantity,
            initial_monetary_risk=row.initial_monetary_risk,
            last_valuation_at=row.last_valuation_at,
        )


def _interval() -> timedelta:
    return timedelta(minutes=15)
