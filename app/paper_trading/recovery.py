"""Safe Phase 15 restart recovery from committed paper facts."""

from dataclasses import dataclass
from decimal import Decimal

from app.domain.models.market_data import InstrumentId
from app.domain.value_objects.identifiers import PortfolioId, SessionId
from app.indicators.engine import IndicatorEngine
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.backtesting.processing import (
    ProcessingCheckpointRecord,
    SqlAlchemyProcessingRepository,
)
from app.infrastructure.repositories.paper_ingestions import (
    SqlAlchemyPaperIngestionRepository,
)
from app.infrastructure.repositories.portfolio.balances import SqlAlchemyBalanceRepository
from app.infrastructure.repositories.portfolio.ledger import SqlAlchemyLedgerRepository
from app.infrastructure.repositories.portfolio.positions import (
    SqlAlchemyPositionRepository,
)
from app.infrastructure.services.recovery import RecoveryCoordinator


@dataclass(frozen=True, slots=True)
class PaperRecoveryState:
    """Rebuilt volatile state and durable cursors for a paper restart."""

    checkpoints: tuple[ProcessingCheckpointRecord, ...]
    mark_prices: dict[InstrumentId, Decimal]


class PaperRecoveryService:
    """Verify projections and rebuild indicators only from processed closes."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    def recover(
        self,
        *,
        session_id: SessionId,
        portfolio_id: PortfolioId,
        indicator_engine: IndicatorEngine,
    ) -> PaperRecoveryState:
        RecoveryCoordinator(self._session_factory).recover(portfolio_id=portfolio_id.value)
        with self._session_factory() as session:
            ledger = SqlAlchemyLedgerRepository(session).list_for_portfolio(portfolio_id)
            SqlAlchemyBalanceRepository(session).assert_matches_ledger(
                portfolio_id,
                ledger,
            )
            SqlAlchemyPositionRepository(session).assert_matches_fills(portfolio_id)
            checkpoints = SqlAlchemyProcessingRepository(session).list_checkpoints(
                session_id
            )
            closes = SqlAlchemyPaperIngestionRepository(session).processed_closes(
                session_id
            )
        checkpoint_by_instrument = {item.instrument: item for item in checkpoints}
        marks: dict[InstrumentId, Decimal] = {}
        for projection in closes:
            checkpoint = checkpoint_by_instrument.get(projection.event.instrument)
            if (
                checkpoint is None
                or checkpoint.last_completed_boundary is None
                or projection.event.close_timestamp > checkpoint.last_completed_boundary
            ):
                continue
            indicator_engine.update(projection.event)
            marks[projection.event.instrument] = projection.event.close
        return PaperRecoveryState(checkpoints=checkpoints, mark_prices=marks)


__all__ = ["PaperRecoveryService", "PaperRecoveryState"]
