"""Direct backtest creation and monotonic lifecycle service."""

from datetime import datetime
from decimal import Decimal

from app.config.snapshots import ConfigurationSnapshot
from app.domain.value_objects.identifiers import ConfigurationId, RunId
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.backtesting.configuration import (
    BacktestRuntimeConfiguration,
    SqlAlchemyBacktestConfigurationRepository,
)
from app.infrastructure.repositories.backtesting.runs import (
    BacktestRunRecord,
    SqlAlchemyBacktestRunRepository,
)


class BacktestRunService:
    """Own run setup and lifecycle without a worker or HTTP endpoint."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    def create(
        self,
        *,
        run_key: str,
        configuration_snapshot: ConfigurationSnapshot,
        opening_quote_balance: Decimal,
        created_at: datetime,
        created_by_actor: str = "backtest-run-service",
    ) -> BacktestRunRecord:
        """Create/reuse configuration, portfolio, deposit, run and checkpoints."""
        with self._session_factory() as session, session.begin():
            configuration = SqlAlchemyBacktestConfigurationRepository(
                session
            ).add_or_get(
                configuration_snapshot,
                created_by_actor=created_by_actor,
                created_at=created_at,
            )
            return SqlAlchemyBacktestRunRepository(session).add_or_get(
                run_key=run_key,
                configuration=configuration,
                opening_quote_balance=opening_quote_balance,
                created_at=created_at,
            )

    def get(self, run_id: RunId) -> BacktestRunRecord:
        with self._session_factory() as session:
            return SqlAlchemyBacktestRunRepository(session).get(run_id)

    def runtime_configuration(
        self,
        configuration_id: ConfigurationId,
    ) -> BacktestRuntimeConfiguration:
        with self._session_factory() as session:
            return SqlAlchemyBacktestConfigurationRepository(session).get(
                configuration_id
            )

    def start(self, run_id: RunId, *, started_at: datetime) -> BacktestRunRecord:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyBacktestRunRepository(session).start(
                run_id,
                started_at=started_at,
            )

    def complete(
        self,
        run_id: RunId,
        *,
        result_checksum: bytes,
        completed_at: datetime,
    ) -> BacktestRunRecord:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyBacktestRunRepository(session).complete(
                run_id,
                result_checksum=result_checksum,
                completed_at=completed_at,
            )


__all__ = ["BacktestRunService"]
