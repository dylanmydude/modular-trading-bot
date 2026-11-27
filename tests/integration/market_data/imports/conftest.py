"""PostgreSQL and recorded-provider fixtures for Phase 5 integration tests."""

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.application.ports.clock import Clock
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.market_data.binance.client import (
    BINANCE_PUBLIC_DATA_BASE_URL,
    BinanceMarketDataProvider,
    BinancePublicRestClient,
)
from app.infrastructure.repositories.market_data import (
    SqlAlchemyMarketDataImportUnitOfWorkFactory,
)

FIXTURES = Path(__file__).parents[3] / "fixtures" / "binance"


def load_fixture(name: str) -> object:
    """Load one static Binance public-response fixture."""
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@dataclass
class FixedClock(Clock):
    """Controllable UTC clock for deterministic persistence timestamps."""

    current: datetime

    def now(self) -> datetime:
        return self.current

    def advance_to(self, event_time: datetime) -> None:
        self.current = event_time


@dataclass(frozen=True, slots=True)
class DatabaseHarness:
    """Transaction-isolated repository composition for one test."""

    connection: Connection
    session_factory: SessionFactory
    unit_of_work_factory: SqlAlchemyMarketDataImportUnitOfWorkFactory

    def add_import_job(self, job_id: object, *, key: str) -> None:
        from app.domain.value_objects.identifiers import JobId

        if not isinstance(job_id, JobId):
            raise TypeError("job_id must be a JobId")
        self.connection.execute(
            text(
                """
                INSERT INTO jobs
                    (id, job_type, status, payload, payload_schema_version,
                     unique_job_key, priority, available_at, claimed_by, lease_token,
                     claimed_at, heartbeat_at, lease_expires_at, attempts, max_attempts,
                     cancel_requested_at, error_code, error_summary, result_type, result_id,
                     created_at, started_at, completed_at, updated_at)
                VALUES
                    (:id, 'IMPORT_MARKET_DATA', 'QUEUED', '{}'::jsonb, 1,
                     :job_key, 0, '2024-01-01 00:00:00+00', NULL, NULL,
                     NULL, NULL, NULL, 0, 3, NULL, NULL, NULL, NULL, NULL,
                     '2024-01-01 00:00:00+00', NULL, NULL,
                     '2024-01-01 00:00:00+00')
                """
            ),
            {"id": job_id.value, "job_key": key},
        )


@pytest.fixture
def database_harness() -> Iterator[DatabaseHarness]:
    """Provide savepoint-based units under one rolled-back outer transaction."""
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    with engine.connect() as connection:
        outer = connection.begin()
        connection.execute(text("SET LOCAL TIME ZONE 'UTC'"))
        factory: SessionFactory = sessionmaker(
            bind=connection,
            class_=Session,
            autoflush=False,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        harness = DatabaseHarness(
            connection=connection,
            session_factory=factory,
            unit_of_work_factory=SqlAlchemyMarketDataImportUnitOfWorkFactory(factory),
        )
        try:
            yield harness
        finally:
            if outer.is_active:
                outer.rollback()
    engine.dispose()


def recorded_provider(
    clock: Clock,
    *,
    page_limit: int,
) -> BinanceMarketDataProvider:
    """Build the real Phase 4 adapter over deterministic warm-up fixtures."""

    def handler(request: httpx.Request) -> httpx.Response:
        symbol = request.url.params["symbol"]
        if request.url.path == "/api/v3/exchangeInfo":
            return httpx.Response(
                200,
                request=request,
                json=load_fixture(f"{symbol.lower()}_exchange_info.json"),
            )
        if request.url.path != "/api/v3/klines":
            return httpx.Response(404, request=request)
        payload = load_fixture(f"{symbol.lower()}_warmup_15m.json")
        assert isinstance(payload, list)
        start = int(request.url.params["startTime"])
        end = int(request.url.params["endTime"])
        limit = int(request.url.params["limit"])
        selected = [row for row in payload if start <= row[0] <= end][:limit]
        return httpx.Response(200, request=request, json=selected)

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        base_url=BINANCE_PUBLIC_DATA_BASE_URL,
        timeout=1,
    )
    return BinanceMarketDataProvider(
        client=BinancePublicRestClient(http_client=client, sleeper=lambda _delay: None),
        clock=clock,
        historical_page_limit=page_limit,
    )


@pytest.fixture
def fixed_clock() -> FixedClock:
    """Return a time after the complete six-hour test range."""
    return FixedClock(datetime(2024, 1, 1, 6, 1, tzinfo=UTC))


@pytest.fixture
def unique_key() -> str:
    """Avoid natural-key collisions if a failed test leaves diagnostic output."""
    return str(uuid4())
