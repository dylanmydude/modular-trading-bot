from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.application.models.jobs import (
    JOB_PAYLOAD_SCHEMA_VERSION,
    BacktestRunJobPayload,
    JobRecord,
    JobType,
    PaperSessionJobPayload,
    WorkerJobStatus,
    parse_job_payload,
    parse_paper_job_payload,
)
from app.domain.value_objects.identifiers import JobId
from app.infrastructure.market_data.binance.client import adapter_has_no_secret_headers

NOW = datetime(2024, 1, 1, tzinfo=UTC)


def test_general_worker_parser_rejects_paper_work() -> None:
    payload = PaperSessionJobPayload(
        session_id=UUID("70000000-0000-4000-8000-000000000001")
    )
    with pytest.raises(ValueError, match="general worker"):
        parse_job_payload(JobType.ORCHESTRATE_PAPER_SESSION, payload.model_dump())
    assert parse_paper_job_payload(
        JobType.ORCHESTRATE_PAPER_SESSION,
        payload.model_dump(),
    ) == payload


def test_paper_parser_rejects_general_work() -> None:
    payload = BacktestRunJobPayload(
        run_id=UUID("40000000-0000-4000-8000-000000000001")
    )
    with pytest.raises(ValueError, match="only paper-session"):
        parse_paper_job_payload(JobType.RUN_BACKTEST, payload.model_dump())


def test_public_adapter_has_no_credential_path() -> None:
    assert adapter_has_no_secret_headers()
    assert JOB_PAYLOAD_SCHEMA_VERSION == 1
    assert "credential" not in " ".join(PaperSessionJobPayload.model_fields).lower()


def make_paper_job() -> JobRecord:
    payload = PaperSessionJobPayload(
        session_id=UUID("70000000-0000-4000-8000-000000000001")
    )
    return JobRecord(
        job_id=JobId.from_string("71000000-0000-4000-8000-000000000001"),
        job_type=JobType.ORCHESTRATE_PAPER_SESSION,
        status=WorkerJobStatus.QUEUED,
        payload=payload.model_dump(mode="json"),
        payload_schema_version=1,
        unique_job_key="paper-session:test",
        priority=0,
        available_at=NOW,
        attempts=0,
        max_attempts=3,
        created_at=NOW,
        updated_at=NOW,
    )
