"""SQLAlchemy transaction bundle for one historical import unit."""

from types import TracebackType

from sqlalchemy.orm import Session, SessionTransaction

from app.application.ports.market_data_persistence import (
    CanonicalCandlePersistenceRepository,
    DatasetMembershipRepository,
    HistoricalDatasetRepository,
    ImportCheckpointRepository,
    InstrumentRepository,
    InstrumentRuleVersionRepository,
    MarketDataImportUnitOfWork,
    SourceObservationRepository,
)
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.market_data.candles import (
    SqlAlchemyCanonicalCandleRepository,
)
from app.infrastructure.repositories.market_data.checkpoints import (
    SqlAlchemyImportCheckpointRepository,
)
from app.infrastructure.repositories.market_data.datasets import (
    SqlAlchemyHistoricalDatasetRepository,
)
from app.infrastructure.repositories.market_data.instrument_rules import (
    SqlAlchemyInstrumentRuleVersionRepository,
)
from app.infrastructure.repositories.market_data.instruments import (
    SqlAlchemyInstrumentRepository,
)
from app.infrastructure.repositories.market_data.memberships import (
    SqlAlchemyDatasetMembershipRepository,
)
from app.infrastructure.repositories.market_data.observations import (
    SqlAlchemySourceObservationRepository,
)


class SqlAlchemyMarketDataImportUnitOfWork:
    """Give every page one explicit all-or-nothing database transaction."""

    instruments: InstrumentRepository
    instrument_rules: InstrumentRuleVersionRepository
    candles: CanonicalCandlePersistenceRepository
    observations: SourceObservationRepository
    datasets: HistoricalDatasetRepository
    memberships: DatasetMembershipRepository
    checkpoints: ImportCheckpointRepository

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory
        self._session: Session | None = None
        self._transaction: SessionTransaction | None = None

    def __enter__(self) -> "SqlAlchemyMarketDataImportUnitOfWork":
        """Open one fresh session and transaction."""
        if self._session is not None:
            raise RuntimeError("market-data unit of work cannot be re-entered")
        session = self._session_factory()
        transaction = session.begin()
        self._session = session
        self._transaction = transaction
        self.instruments = SqlAlchemyInstrumentRepository(session)
        self.instrument_rules = SqlAlchemyInstrumentRuleVersionRepository(session)
        self.candles = SqlAlchemyCanonicalCandleRepository(session)
        self.observations = SqlAlchemySourceObservationRepository(session)
        self.datasets = SqlAlchemyHistoricalDatasetRepository(session)
        self.memberships = SqlAlchemyDatasetMembershipRepository(session)
        self.checkpoints = SqlAlchemyImportCheckpointRepository(session)
        return self

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Commit success or roll back every page effect on failure."""
        session = self._session
        transaction = self._transaction
        if session is None or transaction is None:
            raise RuntimeError("market-data unit of work was not entered")
        try:
            if exception_type is None:
                transaction.commit()
            else:
                transaction.rollback()
        finally:
            session.close()
            self._session = None
            self._transaction = None


class SqlAlchemyMarketDataImportUnitOfWorkFactory:
    """Create fresh SQLAlchemy import units for application services."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    def __call__(self) -> MarketDataImportUnitOfWork:
        """Return an unopened import transaction bundle."""
        return SqlAlchemyMarketDataImportUnitOfWork(self._session_factory)
