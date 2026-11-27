import asyncio
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from app.api.auth import ManagementAuthenticator
from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.market_data import (
    BTC_USDT,
    CandleValidationStatus,
    InstrumentId,
)
from app.domain.value_objects.identifiers import SessionId
from app.domain.value_objects.time import CandleInterval
from app.infrastructure.database.mappings.contexts_jobs import PaperSessionRow
from app.infrastructure.database.mappings.market_data import CandleSourceObservationRow
from app.infrastructure.database.mappings.operations_audit_reporting import AuditEventRow
from app.infrastructure.repositories.audit import SqlAlchemyApiAuditRepository
from app.infrastructure.repositories.paper_ingestions import (
    PaperContinuityStatus,
    PaperFreshnessStatus,
    PaperProcessingStatus,
    SqlAlchemyPaperIngestionRepository,
)
from app.infrastructure.repositories.paper_sessions import (
    PaperSessionActiveError,
    PaperSessionRecord,
    SqlAlchemyPaperSessionRepository,
)
from app.infrastructure.services.jobs import JobQueueService
from app.infrastructure.services.management import ManagementCommandService
from app.infrastructure.services.management_queries import ManagementQueryService
from app.main import create_app
from tests.integration.paper_trading.conftest import NOW, PaperRepositoryHarness

READ_TOKEN = "phase15-read-token"
OPERATOR_TOKEN = "phase15-operator-token"
FIRST_OPEN = NOW.replace(minute=0)
BOUNDARY = FIRST_OPEN + timedelta(minutes=15)


async def request(
    app: object,
    method: str,
    path: str,
    *,
    token: str,
    key: str | None = None,
    payload: object | None = None,
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["Idempotency-Key"] = key
    transport = httpx.ASGITransport(app=app)  # type: ignore[arg-type]
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, headers=headers, json=payload)


def test_authenticated_create_start_status_and_paper_only_lease(
    paper_repository_harness: PaperRepositoryHarness,
) -> None:
    harness = paper_repository_harness
    authenticator = ManagementAuthenticator(
        read_token=SecretStr(READ_TOKEN),
        operator_token=SecretStr(OPERATOR_TOKEN),
        read_actor="paper-reader",
        operator_actor="paper-operator",
    )
    app = create_app(
        engine=harness.engine,
        authenticator=authenticator,
        command_service=ManagementCommandService(
            harness.session_factory,
            clock=lambda: NOW,
        ),
        query_service=ManagementQueryService(harness.session_factory),
    )
    create_key = f"paper-create-{harness.key}"
    created = asyncio.run(
        request(
            app,
            "POST",
            "/api/v1/paper-sessions",
            token=OPERATOR_TOKEN,
            key=create_key,
            payload={
                "configuration_id": str(harness.configuration.configuration_id),
                "opening_quote_balance": "10000",
            },
        )
    )
    replay = asyncio.run(
        request(
            app,
            "POST",
            "/api/v1/paper-sessions",
            token=OPERATOR_TOKEN,
            key=create_key,
            payload={
                "configuration_id": str(harness.configuration.configuration_id),
                "opening_quote_balance": "10000",
            },
        )
    )
    assert created.status_code == replay.status_code == 201
    assert replay.json()["replayed"] is True
    session_id = UUID(created.json()["resource"]["session_id"])
    jobs = JobQueueService(harness.session_factory)
    assert jobs.claim_next_paper(worker_id="idle-paper-test", now=NOW) is None

    denied = asyncio.run(
        request(
            app,
            "POST",
            f"/api/v1/paper-sessions/{session_id}/start",
            token=READ_TOKEN,
            key=f"paper-start-denied-{harness.key}",
            payload={"priority": 5},
        )
    )
    assert denied.status_code == 403
    started = asyncio.run(
        request(
            app,
            "POST",
            f"/api/v1/paper-sessions/{session_id}/start",
            token=OPERATOR_TOKEN,
            key=f"paper-start-{harness.key}",
            payload={"priority": 5},
        )
    )
    inspected = asyncio.run(
        request(
            app,
            "GET",
            f"/api/v1/paper-sessions/{session_id}",
            token=READ_TOKEN,
        )
    )
    assert started.status_code == 202
    assert started.json()["resource"]["status"] == "start_requested"
    assert inspected.status_code == 200
    assert inspected.json()["status"] == "START_REQUESTED"
    with harness.session_factory() as session:
        persisted = session.get(PaperSessionRow, session_id)
        assert persisted is not None
        assert persisted.start_audit_event_id is not None
        start_audit = session.get(AuditEventRow, persisted.start_audit_event_id)
        assert start_audit is not None
        assert start_audit.event_type == "PAPER_SESSION_START_REQUESTED"

    assert jobs.claim_next(worker_id="general-test", now=NOW) is None
    claimed = jobs.claim_next_paper(worker_id="paper-test", now=NOW)
    assert claimed is not None
    assert claimed.claimed_by == "paper-test"
    assert jobs.claim_next_paper(worker_id="paper-test-2", now=NOW) is None

    stop_key = f"paper-stop-{harness.key}"
    stopped = asyncio.run(
        request(
            app,
            "POST",
            f"/api/v1/paper-sessions/{session_id}/stop",
            token=OPERATOR_TOKEN,
            key=stop_key,
            payload={},
        )
    )
    stop_replay = asyncio.run(
        request(
            app,
            "POST",
            f"/api/v1/paper-sessions/{session_id}/stop",
            token=OPERATOR_TOKEN,
            key=stop_key,
            payload={},
        )
    )
    final_status = asyncio.run(
        request(
            app,
            "GET",
            f"/api/v1/paper-sessions/{session_id}",
            token=READ_TOKEN,
        )
    )
    assert stopped.status_code == stop_replay.status_code == 202
    assert stopped.json()["resource"]["status"] == "stop_requested"
    assert stop_replay.json()["replayed"] is True
    assert final_status.json()["status"] == "STOP_REQUESTED"


def test_one_active_session_per_portfolio(
    paper_repository_harness: PaperRepositoryHarness,
) -> None:
    harness = paper_repository_harness
    first = create_and_start(harness, suffix="active-first")
    second_id = SessionId.from_string(str(uuid4()))
    with harness.session_factory() as session, session.begin():
        session.add(
            PaperSessionRow(
                id=second_id.value,
                session_key=f"phase15:{harness.key}:active-second",
                configuration_snapshot_id=harness.configuration.configuration_id.value,
                strategy_definition_id=harness.configuration.strategy_definition_id,
                portfolio_id=first.portfolio_id.value,
                status="CREATED",
                start_audit_event_id=None,
                poll_after=None,
                started_at=None,
                stopped_at=None,
                failure_code=None,
                failure_summary=None,
                created_at=NOW,
                updated_at=NOW,
            )
        )
    with harness.session_factory() as session, session.begin():
        audit = SqlAlchemyApiAuditRepository(session).add_success(
            event_type="PAPER_SESSION_START_REQUESTED",
            actor_id="phase15-test",
            request_id=uuid4(),
            correlation_id=uuid4(),
            idempotency_key=f"active-second:{harness.key}",
            target_type="PAPER_SESSION",
            target_id=second_id.value,
            request_checksum="a" * 64,
            after_state={"status": "start_requested"},
            occurred_at=NOW,
        )
        with pytest.raises(PaperSessionActiveError):
            SqlAlchemyPaperSessionRepository(session).request_start(
                second_id,
                start_audit_event_id=audit.audit_id,
                first_candle_open=FIRST_OPEN,
                poll_after=BOUNDARY + timedelta(seconds=2),
                requested_at=NOW,
                configuration=harness.configuration,
            )


def test_ingestion_handles_fresh_duplicate_stale_gap_out_of_order_and_conflict(
    paper_repository_harness: PaperRepositoryHarness,
) -> None:
    harness = paper_repository_harness
    fresh_session = create_and_start(harness, suffix="fresh")
    event = close_event()
    with harness.session_factory() as session, session.begin():
        repository = SqlAlchemyPaperIngestionRepository(session)
        fresh = repository.record_close(
            session_id=fresh_session.session_id,
            event=event,
            received_at=BOUNDARY + timedelta(seconds=2),
            freshness_tolerance=timedelta(seconds=60),
        )
        duplicate = repository.record_close(
            session_id=fresh_session.session_id,
            event=event,
            received_at=BOUNDARY + timedelta(seconds=3),
            freshness_tolerance=timedelta(seconds=60),
        )
        observation_count = session.scalar(
            select(func.count(CandleSourceObservationRow.id)).where(
                CandleSourceObservationRow.paper_session_id
                == fresh_session.session_id.value
            )
        )
    assert fresh.freshness_status is PaperFreshnessStatus.FRESH
    assert fresh.continuity_status is PaperContinuityStatus.CONTINUOUS
    assert fresh.processing_status is PaperProcessingStatus.ELIGIBLE
    assert duplicate.ingestion_id == fresh.ingestion_id
    assert observation_count == 1

    stale_session = create_and_start(harness, suffix="stale")
    with harness.session_factory() as session, session.begin():
        stale = SqlAlchemyPaperIngestionRepository(session).record_close(
            session_id=stale_session.session_id,
            event=event,
            received_at=BOUNDARY + timedelta(seconds=61),
            freshness_tolerance=timedelta(seconds=60),
        )
    assert stale.freshness_status is PaperFreshnessStatus.STALE
    assert stale.processing_status is PaperProcessingStatus.BLOCKED

    gap_session = create_and_start(harness, suffix="gap")
    with harness.session_factory() as session, session.begin():
        gap = SqlAlchemyPaperIngestionRepository(session).record_close(
            session_id=gap_session.session_id,
            event=close_event(opening=FIRST_OPEN + timedelta(minutes=15)),
            received_at=BOUNDARY + timedelta(minutes=15, seconds=2),
            freshness_tolerance=timedelta(seconds=60),
        )
    assert gap.continuity_status is PaperContinuityStatus.GAP
    assert gap.processing_status is PaperProcessingStatus.BLOCKED

    out_of_order_session = create_and_start(harness, suffix="out-of-order")
    with harness.session_factory() as session, session.begin():
        out_of_order = SqlAlchemyPaperIngestionRepository(session).record_close(
            session_id=out_of_order_session.session_id,
            event=close_event(opening=FIRST_OPEN - timedelta(minutes=15)),
            received_at=BOUNDARY + timedelta(seconds=2),
            freshness_tolerance=timedelta(seconds=60),
        )
    assert out_of_order.continuity_status is PaperContinuityStatus.OUT_OF_ORDER
    assert out_of_order.processing_status is PaperProcessingStatus.BLOCKED

    conflict_session = create_and_start(harness, suffix="conflict")
    with harness.session_factory() as session, session.begin():
        conflict = SqlAlchemyPaperIngestionRepository(session).record_close(
            session_id=conflict_session.session_id,
            event=close_event(close=Decimal("100.5")),
            received_at=BOUNDARY + timedelta(seconds=2),
            freshness_tolerance=timedelta(seconds=60),
        )
    assert conflict.continuity_status is PaperContinuityStatus.CONFLICT
    assert conflict.processing_status is PaperProcessingStatus.BLOCKED


def test_missing_and_open_only_observations_are_independent(
    paper_repository_harness: PaperRepositoryHarness,
) -> None:
    harness = paper_repository_harness
    record = create_and_start(harness, suffix="open-only")
    opening = ExecutableOpenEvent(
        instrument=BTC_USDT,
        interval=CandleInterval.FIFTEEN_MINUTES,
        opening_timestamp=BOUNDARY,
        executable_reference_open_price=Decimal("101"),
        source_identity="BINANCE:BTCUSDT:15m:1704111300000",
        observation_timestamp=BOUNDARY + timedelta(seconds=2),
    )
    with harness.session_factory() as session, session.begin():
        repository = SqlAlchemyPaperIngestionRepository(session)
        missing_id = repository.record_missing(
            session_id=record.session_id,
            instrument=BTC_USDT,
            expected_open_time=FIRST_OPEN,
            phase="CLOSE",
            observed_at=BOUNDARY + timedelta(seconds=60),
        )
        observed = repository.record_open(
            session_id=record.session_id,
            event=opening,
            freshness_deadline=BOUNDARY + timedelta(seconds=60),
        )
        missing = session.get(CandleSourceObservationRow, missing_id)
        source = session.get(
            CandleSourceObservationRow,
            observed.source_observation_id,
        )
    assert missing is not None and missing.outcome == "INCOMPLETE"
    assert source is not None and source.candle_id is None
    assert observed.fresh
    assert observed.projection.historical_candle_id is None
    assert observed.projection.observation_timestamp == opening.observation_timestamp
    assert not hasattr(observed.projection, "high")
    assert not hasattr(observed.projection, "close")


def create_and_start(
    harness: PaperRepositoryHarness,
    *,
    suffix: str,
) -> PaperSessionRecord:
    with harness.session_factory() as session, session.begin():
        repository = SqlAlchemyPaperSessionRepository(session)
        created = repository.add_or_get(
            session_key=f"phase15:{harness.key}:{suffix}",
            configuration=harness.configuration,
            opening_quote_balance=Decimal("10000"),
            created_at=NOW,
        )
        audit = SqlAlchemyApiAuditRepository(session).add_success(
            event_type="PAPER_SESSION_START_REQUESTED",
            actor_id="phase15-test",
            request_id=uuid4(),
            correlation_id=uuid4(),
            idempotency_key=f"{harness.key}:{suffix}",
            target_type="PAPER_SESSION",
            target_id=created.session_id.value,
            request_checksum="b" * 64,
            after_state={"status": "start_requested"},
            occurred_at=NOW,
        )
        return repository.request_start(
            created.session_id,
            start_audit_event_id=audit.audit_id,
            first_candle_open=FIRST_OPEN,
            poll_after=BOUNDARY + timedelta(seconds=2),
            requested_at=NOW,
            configuration=harness.configuration,
        )


def close_event(
    *,
    instrument: InstrumentId = BTC_USDT,
    opening: object = FIRST_OPEN,
    close: Decimal = Decimal("101"),
) -> CompletedCandleEvent:
    assert isinstance(opening, type(NOW))
    source_symbol = "BTCUSDT" if instrument == BTC_USDT else "ETHUSDT"
    return CompletedCandleEvent(
        instrument=instrument,
        interval=CandleInterval.FIFTEEN_MINUTES,
        open_timestamp=opening,
        close_timestamp=opening + timedelta(minutes=15),
        open=Decimal("100"),
        high=Decimal("102"),
        low=Decimal("99"),
        close=close,
        volume=Decimal("10"),
        source_identity=f"BINANCE:{source_symbol}:15m:{int(opening.timestamp() * 1000)}",
        closed=True,
        validation_status=CandleValidationStatus.VALIDATED,
    )
