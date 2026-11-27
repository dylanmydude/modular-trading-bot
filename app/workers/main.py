"""Process entry point for the general PostgreSQL worker."""

from __future__ import annotations

import os
import signal
import socket
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import cast

from app.application.ports.clock import Clock
from app.application.ports.market_data_persistence import (
    MarketDataImportUnitOfWorkFactory,
)
from app.application.services.import_market_data import (
    HistoricalMarketDataImportService,
)
from app.application.services.seal_dataset import HistoricalDatasetSealingService
from app.backtesting.orchestrator import BacktestOrchestrator
from app.config.settings import Settings
from app.infrastructure.database.engine import create_database_engine
from app.infrastructure.database.session import create_session_factory
from app.infrastructure.market_data.binance import (
    BinanceMarketDataProvider,
    BinancePublicRestClient,
)
from app.infrastructure.repositories.market_data.unit_of_work import (
    SqlAlchemyMarketDataImportUnitOfWorkFactory,
)
from app.infrastructure.services.jobs import JobQueueService
from app.reporting.artifacts import LocalReportArtifactStore
from app.reporting.service import BacktestReportingService
from app.workers.dispatcher import JobDispatcher
from app.workers.recovery import AbandonedJobRecovery
from app.workers.runner import JobRunner, WorkerRunOutcome


class UtcSystemClock(Clock):
    """Real UTC clock; unlike replay clocks it cannot be advanced."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def advance_to(self, event_time: datetime) -> None:
        del event_time
        raise RuntimeError("the worker system clock cannot be advanced")


def main() -> None:
    """Poll general jobs; PostgreSQL itself is the only queue and scheduler."""
    settings = Settings()
    engine = create_database_engine(settings.database_url.get_secret_value())
    session_factory = create_session_factory(engine)
    clock = UtcSystemClock()
    public_client = BinancePublicRestClient()
    market_data_provider = BinanceMarketDataProvider(
        client=public_client,
        clock=clock,
    )
    market_data_units = cast(
        MarketDataImportUnitOfWorkFactory,
        SqlAlchemyMarketDataImportUnitOfWorkFactory(session_factory),
    )
    artifact_root = Path(
        os.environ.get("REPORT_ARTIFACT_ROOT", "/srv/app/report_artifacts")
    )
    dispatcher = JobDispatcher(
        historical_imports=HistoricalMarketDataImportService(
            market_data_provider=market_data_provider,
            unit_of_work_factory=market_data_units,
            clock=clock,
        ),
        dataset_sealing=HistoricalDatasetSealingService(
            unit_of_work_factory=market_data_units,
            clock=clock,
        ),
        backtests=BacktestOrchestrator(session_factory=session_factory),
        reports=BacktestReportingService(
            session_factory=session_factory,
            artifact_store=LocalReportArtifactStore(artifact_root),
        ),
    )
    jobs = JobQueueService(session_factory)
    runner = JobRunner(
        jobs=jobs,
        dispatcher=dispatcher,
        worker_id=os.environ.get("WORKER_ID", f"general-{socket.gethostname()}"),
        now=clock.now,
    )
    recovery = AbandonedJobRecovery(jobs)
    stopped = Event()

    def request_stop(_signal_number: int, _frame: object) -> None:
        stopped.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        while not stopped.is_set():
            recovery.recover(now=clock.now())
            result = runner.run_once()
            if result.outcome is WorkerRunOutcome.IDLE:
                stopped.wait(1)
    finally:
        public_client.close()
        engine.dispose()


if __name__ == "__main__":
    main()
