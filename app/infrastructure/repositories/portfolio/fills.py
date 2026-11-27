"""Immutable complete-fill repository."""

from decimal import localcontext
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.domain.models.intents import TradeSide
from app.domain.models.market_data import InstrumentId
from app.domain.models.orders import Fill
from app.domain.value_objects.identifiers import ConfigurationId, FillId, OrderId, PortfolioId
from app.infrastructure.database.mappings.decisions_execution import FillRow, OrderRow
from app.infrastructure.database.mappings.reference_configuration import InstrumentRow
from app.portfolio.valuation import DECIMAL_PRECISION


class FillPersistenceError(RuntimeError):
    """Raised when one stable fill identity has conflicting immutable facts."""


class SqlAlchemyFillRepository:
    """Persist and recover the one complete fill belonging to an order."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add_or_get(
        self,
        *,
        fill: Fill,
        portfolio_id: PortfolioId,
        instrument_id: UUID,
        executable_open_observation_id: UUID,
    ) -> Fill:
        """Insert once by order identity and verify every exact fill fact."""
        statement = (
            insert(FillRow)
            .values(
                id=fill.fill_id.value,
                order_id=fill.order_id.value,
                portfolio_id=portfolio_id.value,
                instrument_id=instrument_id,
                executable_open_observation_id=executable_open_observation_id,
                fill_time=fill.filled_at,
                side=fill.side.value.upper(),
                quantity=fill.quantity,
                fill_price=fill.price,
                notional=fill.notional,
                reference_open_price=fill.reference_open_price,
                spread_amount=fill.spread_amount,
                slippage_amount=fill.slippage_amount,
                fee_amount=fill.fee,
                fee_asset=fill.fee_asset,
                execution_model_version=fill.execution_model_version,
                fill_checksum=fill.fill_checksum,
                created_at=fill.filled_at,
            )
            .on_conflict_do_nothing(index_elements=(FillRow.order_id,))
        )
        self._session.execute(statement)
        row = self._session.scalar(select(FillRow).where(FillRow.order_id == fill.order_id.value))
        if row is None:
            raise FillPersistenceError("fill insert did not produce a readable row")
        restored = self._to_domain(row)
        if restored != fill:
            raise FillPersistenceError("order already has a different immutable fill")
        return restored

    def get(self, fill_id: FillId) -> Fill:
        row = self._session.get(FillRow, fill_id.value)
        if row is None:
            raise FillPersistenceError("fill does not exist")
        return self._to_domain(row)

    def get_by_order(self, order_id: OrderId) -> Fill | None:
        row = self._session.scalar(select(FillRow).where(FillRow.order_id == order_id.value))
        return None if row is None else self._to_domain(row)

    def list_for_portfolio(self, portfolio_id: PortfolioId) -> tuple[Fill, ...]:
        rows = self._session.scalars(
            select(FillRow)
            .where(FillRow.portfolio_id == portfolio_id.value)
            .order_by(FillRow.fill_time, FillRow.id)
        )
        return tuple(self._to_domain(row) for row in rows)

    def _to_domain(self, row: FillRow) -> Fill:
        order = self._session.get(OrderRow, row.order_id)
        instrument = self._session.get(InstrumentRow, row.instrument_id)
        if order is None or instrument is None:
            raise FillPersistenceError("fill references missing order or instrument")
        with localcontext() as context:
            context.prec = DECIMAL_PRECISION
            unit_cost = (row.spread_amount + row.slippage_amount) / row.quantity
            unrounded = (
                row.reference_open_price + unit_cost
                if row.side == TradeSide.BUY.value.upper()
                else row.reference_open_price - unit_cost
            )
        return Fill(
            fill_id=FillId(row.id),
            order_id=OrderId(row.order_id),
            configuration_id=ConfigurationId(order.configuration_snapshot_id),
            instrument=InstrumentId.parse(instrument.canonical_symbol),
            side=TradeSide(row.side.lower()),
            quantity=row.quantity,
            reference_open_price=row.reference_open_price,
            unrounded_price=unrounded,
            price=row.fill_price,
            notional=row.notional,
            spread_amount=row.spread_amount,
            slippage_amount=row.slippage_amount,
            fee=row.fee_amount,
            fee_asset=row.fee_asset,
            filled_at=row.fill_time,
            execution_model_version=row.execution_model_version,
            fill_checksum=row.fill_checksum,
        )
