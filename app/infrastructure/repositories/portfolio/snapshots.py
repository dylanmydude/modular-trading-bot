"""Immutable portfolio-snapshot repository."""

from datetime import datetime
from decimal import Decimal, localcontext

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.domain.models.market_data import InstrumentId
from app.domain.models.portfolio import Balance, PortfolioSnapshot, Position, PositionStatus
from app.domain.value_objects.identifiers import (
    ConfigurationId,
    PortfolioId,
    PortfolioSnapshotId,
    RunId,
    SessionId,
)
from app.infrastructure.database.mappings.accounting import PortfolioSnapshotRow
from app.portfolio.valuation import DECIMAL_PRECISION


class SnapshotPersistenceError(RuntimeError):
    """Raised when an immutable snapshot boundary conflicts."""


class SqlAlchemyPortfolioSnapshotRepository:
    """Persist one exact valuation for a portfolio/ledger boundary."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add_or_get(self, snapshot: PortfolioSnapshot) -> PortfolioSnapshot:
        if (
            snapshot.snapshot_id is None
            or snapshot.context_id is None
            or snapshot.configuration_id is None
            or snapshot.snapshot_checksum is None
        ):
            raise SnapshotPersistenceError("persisted snapshot requires complete identity")
        context = snapshot.context_id
        statement = (
            insert(PortfolioSnapshotRow)
            .values(
                id=snapshot.snapshot_id.value,
                portfolio_id=snapshot.portfolio_id.value,
                backtest_run_id=context.value if isinstance(context, RunId) else None,
                paper_session_id=context.value if isinstance(context, SessionId) else None,
                configuration_snapshot_id=snapshot.configuration_id.value,
                as_of=snapshot.observed_at,
                cash_available=snapshot.cash_available,
                cash_reserved=snapshot.cash_reserved,
                holdings_value=snapshot.holdings_value,
                equity=snapshot.equity,
                realised_pnl=snapshot.realised_profit_and_loss,
                unrealised_pnl=snapshot.unrealised_profit_and_loss,
                fees_total=snapshot.fees_total,
                slippage_total=snapshot.slippage_total,
                gross_exposure=snapshot.gross_exposure,
                drawdown_amount=snapshot.drawdown_amount,
                drawdown_rate=snapshot.drawdown_rate,
                valuation_prices={
                    str(instrument): format(price, "f")
                    for instrument, price in snapshot.valuation_prices
                },
                last_ledger_sequence=snapshot.last_ledger_sequence,
                snapshot_checksum=snapshot.snapshot_checksum,
                created_at=snapshot.observed_at,
            )
            .on_conflict_do_nothing(
                index_elements=(
                    PortfolioSnapshotRow.portfolio_id,
                    PortfolioSnapshotRow.as_of,
                    PortfolioSnapshotRow.last_ledger_sequence,
                )
            )
        )
        self._session.execute(statement)
        row = self._session.scalar(
            select(PortfolioSnapshotRow).where(
                PortfolioSnapshotRow.portfolio_id == snapshot.portfolio_id.value,
                PortfolioSnapshotRow.as_of == snapshot.observed_at,
                PortfolioSnapshotRow.last_ledger_sequence == snapshot.last_ledger_sequence,
            )
        )
        if row is None:
            raise SnapshotPersistenceError("snapshot insert did not produce a readable row")
        restored = self._to_domain(row, snapshot.balances, snapshot.positions)
        if restored != snapshot:
            raise SnapshotPersistenceError("snapshot boundary has conflicting immutable values")
        return restored

    def get(
        self,
        snapshot_id: PortfolioSnapshotId,
        *,
        balances: tuple[Balance, ...],
        positions: tuple[Position, ...],
    ) -> PortfolioSnapshot:
        row = self._session.get(PortfolioSnapshotRow, snapshot_id.value)
        if row is None:
            raise SnapshotPersistenceError("portfolio snapshot does not exist")
        return self._to_domain(row, balances, positions)

    def get_for_boundary(
        self,
        *,
        portfolio_id: PortfolioId,
        as_of: datetime,
        last_ledger_sequence: int,
        balances: tuple[Balance, ...],
        positions: tuple[Position, ...],
    ) -> PortfolioSnapshot:
        row = self._session.scalar(
            select(PortfolioSnapshotRow).where(
                PortfolioSnapshotRow.portfolio_id == portfolio_id.value,
                PortfolioSnapshotRow.as_of == as_of,
                PortfolioSnapshotRow.last_ledger_sequence == last_ledger_sequence,
            )
        )
        if row is None:
            raise SnapshotPersistenceError("portfolio boundary snapshot does not exist")
        return self._to_domain(row, balances, positions)

    @staticmethod
    def _to_domain(
        row: PortfolioSnapshotRow,
        balances: tuple[Balance, ...],
        positions: tuple[Position, ...],
    ) -> PortfolioSnapshot:
        context_id: RunId | SessionId
        if row.backtest_run_id is not None:
            context_id = RunId(row.backtest_run_id)
        elif row.paper_session_id is not None:
            context_id = SessionId(row.paper_session_id)
        else:
            raise SnapshotPersistenceError("snapshot context is missing")
        prices = tuple(
            sorted(
                (
                    (InstrumentId.parse(instrument), Decimal(value))
                    for instrument, value in row.valuation_prices.items()
                ),
                key=lambda item: str(item[0]),
            )
        )
        price_map = dict(prices)
        with localcontext() as context:
            context.prec = DECIMAL_PRECISION
            exposures = tuple(
                sorted(
                    (
                        (position.instrument, position.quantity * price_map[position.instrument])
                        for position in positions
                        if position.status is not PositionStatus.CLOSED
                    ),
                    key=lambda item: str(item[0]),
                )
            )
        if not exposures and row.gross_exposure > Decimal(0) and len(prices) == 1:
            exposures = ((prices[0][0], row.gross_exposure),)
        return PortfolioSnapshot(
            portfolio_id=PortfolioId(row.portfolio_id),
            balances=balances,
            positions=positions,
            equity=row.equity,
            realised_profit_and_loss=row.realised_pnl,
            unrealised_profit_and_loss=row.unrealised_pnl,
            observed_at=row.as_of,
            snapshot_id=PortfolioSnapshotId(row.id),
            context_id=context_id,
            configuration_id=ConfigurationId(row.configuration_snapshot_id),
            cash_available=row.cash_available,
            cash_reserved=row.cash_reserved,
            holdings_value=row.holdings_value,
            fees_total=row.fees_total,
            slippage_total=row.slippage_total,
            gross_exposure=row.gross_exposure,
            per_instrument_exposure=exposures,
            valuation_prices=prices,
            drawdown_amount=row.drawdown_amount,
            drawdown_rate=row.drawdown_rate,
            last_ledger_sequence=row.last_ledger_sequence,
            snapshot_checksum=row.snapshot_checksum,
        )
