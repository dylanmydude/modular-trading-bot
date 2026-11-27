"""Process entry point for explicitly queued paper-session work."""

from __future__ import annotations

import os
import signal
import socket
from threading import Event

from app.config.settings import Settings
from app.infrastructure.database.engine import create_database_engine
from app.infrastructure.database.session import create_session_factory
from app.infrastructure.market_data.binance import (
    BinanceMarketDataProvider,
    BinancePublicRestClient,
)
from app.infrastructure.services.jobs import JobQueueService
from app.paper_trading.orchestrator import PaperOrchestrator
from app.paper_trading.real_clock import RealUtcClock
from app.workers.dispatcher import PaperJobDispatcher
from app.workers.recovery import AbandonedJobRecovery
from app.workers.runner import JobRunner, WorkerRunOutcome


def main() -> None:
    """Poll paper-only jobs without creating or starting any session."""
    settings = Settings()
    engine = create_database_engine(settings.database_url.get_secret_value())
    session_factory = create_session_factory(engine)
    clock = RealUtcClock()
    public_client = BinancePublicRestClient()
    provider = BinanceMarketDataProvider(client=public_client, clock=clock)
    jobs = JobQueueService(session_factory)
    runner = JobRunner(
        jobs=jobs,
        dispatcher=PaperJobDispatcher(
            paper_sessions=PaperOrchestrator(
                session_factory=session_factory,
                market_data=provider,
                clock=clock,
                wait_until=clock.wait_until,
            )
        ),
        worker_id=os.environ.get(
            "PAPER_WORKER_ID",
            f"paper-{socket.gethostname()}",
        ),
        now=clock.now,
        paper_only=True,
    )
    recovery = AbandonedJobRecovery(jobs, paper_only=True)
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


__all__ = ["main"]
