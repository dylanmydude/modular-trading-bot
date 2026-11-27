"""Typed contracts for PostgreSQL-backed background work."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.domain.value_objects.identifiers import JobId
from app.domain.value_objects.time import ensure_utc
from app.reporting.read_models import ReportFormat

JOB_PAYLOAD_SCHEMA_VERSION = 1
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_LEASE_DURATION = timedelta(seconds=60)
DEFAULT_HEARTBEAT_INTERVAL = timedelta(seconds=10)
DEFAULT_RETRY_BASE_DELAY = timedelta(seconds=1)
MAXIMUM_RETRY_DELAY = timedelta(minutes=5)


class JobType(StrEnum):
    """Database job-type values."""

    IMPORT_MARKET_DATA = "IMPORT_MARKET_DATA"
    RUN_BACKTEST = "RUN_BACKTEST"
    GENERATE_REPORT = "GENERATE_REPORT"
    RECONCILE_PORTFOLIO = "RECONCILE_PORTFOLIO"
    ORCHESTRATE_PAPER_SESSION = "ORCHESTRATE_PAPER_SESSION"


GENERAL_WORKER_JOB_TYPES = (
    JobType.IMPORT_MARKET_DATA,
    JobType.RUN_BACKTEST,
    JobType.GENERATE_REPORT,
)


class WorkerJobStatus(StrEnum):
    """Complete lifecycle used by the durable queue."""

    QUEUED = "QUEUED"
    CLAIMED = "CLAIMED"
    RUNNING = "RUNNING"
    RETRY_WAIT = "RETRY_WAIT"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"


class JobAttemptOutcome(StrEnum):
    """Append-oriented attempt outcomes."""

    CLAIMED = "CLAIMED"
    COMPLETED = "COMPLETED"
    RETRYABLE_FAILURE = "RETRYABLE_FAILURE"
    TERMINAL_FAILURE = "TERMINAL_FAILURE"
    CANCELLED = "CANCELLED"
    ABANDONED = "ABANDONED"


class _JobPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1


class HistoricalImportJobPayload(_JobPayload):
    """Versioned input for the accepted Phase 5 import and seal services."""

    dataset_key: Annotated[str, Field(min_length=1, max_length=200)]
    requested_start: datetime
    requested_end: datetime

    @field_validator("dataset_key")
    @classmethod
    def _dataset_key_is_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("dataset key must not be blank")
        return value

    @field_validator("requested_start", "requested_end")
    @classmethod
    def _timestamp_is_utc(cls, value: datetime) -> datetime:
        return ensure_utc(value, "historical import timestamp")

    @model_validator(mode="after")
    def _range_is_ordered(self) -> HistoricalImportJobPayload:
        if self.requested_end <= self.requested_start:
            raise ValueError("historical import end must be after start")
        return self


class BacktestRunJobPayload(_JobPayload):
    """Versioned input for resuming one already-created Phase 11 run."""

    run_id: UUID


class ReportGenerationJobPayload(_JobPayload):
    """Versioned input for one Phase 12 report format."""

    run_id: UUID
    report_format: ReportFormat


class PaperSessionJobPayload(_JobPayload):
    """Versioned input for one explicitly started paper session."""

    session_id: UUID


TypedJobPayload = (
    HistoricalImportJobPayload
    | BacktestRunJobPayload
    | ReportGenerationJobPayload
    | PaperSessionJobPayload
)


@dataclass(frozen=True, slots=True)
class JobResultReference:
    """Typed durable result written only after domain work commits."""

    result_type: str
    result_id: UUID

    def __post_init__(self) -> None:
        if not self.result_type.strip():
            raise ValueError("job result type must not be blank")


@dataclass(frozen=True, slots=True)
class JobRecord:
    """Immutable read model for one mutable queue projection."""

    job_id: JobId
    job_type: JobType
    status: WorkerJobStatus
    payload: dict[str, object]
    payload_schema_version: int
    unique_job_key: str
    priority: int
    available_at: datetime
    attempts: int
    max_attempts: int
    created_at: datetime
    updated_at: datetime
    claimed_by: str | None = None
    lease_token: UUID | None = None
    claimed_at: datetime | None = None
    heartbeat_at: datetime | None = None
    lease_expires_at: datetime | None = None
    cancel_requested_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error_code: str | None = None
    error_summary: str | None = None
    result: JobResultReference | None = None

    @property
    def is_cancel_requested(self) -> bool:
        """Return whether cooperative cancellation has been requested."""
        return self.cancel_requested_at is not None

    def require_lease_token(self) -> UUID:
        """Return the active token or reject an unleased record."""
        if self.lease_token is None:
            raise RuntimeError("job record has no active lease")
        return self.lease_token


@dataclass(frozen=True, slots=True)
class JobAttemptRecord:
    """Read model for one claim attempt."""

    attempt_id: UUID
    job_id: JobId
    attempt_number: int
    lease_token: UUID
    worker_id: str
    outcome: JobAttemptOutcome
    started_at: datetime
    last_heartbeat_at: datetime
    finished_at: datetime | None
    error_code: str | None
    error_summary: str | None
    checkpoint_reference: dict[str, object] | None


def retry_backoff(
    attempt_number: int,
    *,
    base_delay: timedelta = DEFAULT_RETRY_BASE_DELAY,
    maximum_delay: timedelta = MAXIMUM_RETRY_DELAY,
) -> timedelta:
    """Return bounded exponential back-off for a completed attempt."""
    if attempt_number < 1:
        raise ValueError("attempt number must be positive")
    if base_delay <= timedelta(0) or maximum_delay <= timedelta(0):
        raise ValueError("retry delays must be positive")
    seconds = base_delay.total_seconds() * (2 ** (attempt_number - 1))
    return min(timedelta(seconds=seconds), maximum_delay)


def parse_job_payload(job_type: JobType, payload: object) -> TypedJobPayload:
    """Validate a persisted payload against its exact type contract."""
    if job_type is JobType.IMPORT_MARKET_DATA:
        return HistoricalImportJobPayload.model_validate(payload)
    if job_type is JobType.RUN_BACKTEST:
        return BacktestRunJobPayload.model_validate(payload)
    if job_type is JobType.GENERATE_REPORT:
        return ReportGenerationJobPayload.model_validate(payload)
    raise ValueError(f"job type {job_type.value} is not handled by a general worker")


def parse_paper_job_payload(job_type: JobType, payload: object) -> PaperSessionJobPayload:
    """Validate the sole payload accepted by a paper-only worker."""
    if job_type is not JobType.ORCHESTRATE_PAPER_SESSION:
        raise ValueError("paper worker accepts only paper-session jobs")
    return PaperSessionJobPayload.model_validate(payload)


__all__ = [
    "DEFAULT_HEARTBEAT_INTERVAL",
    "DEFAULT_LEASE_DURATION",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_RETRY_BASE_DELAY",
    "GENERAL_WORKER_JOB_TYPES",
    "JOB_PAYLOAD_SCHEMA_VERSION",
    "MAXIMUM_RETRY_DELAY",
    "BacktestRunJobPayload",
    "HistoricalImportJobPayload",
    "JobAttemptOutcome",
    "JobAttemptRecord",
    "JobRecord",
    "JobResultReference",
    "JobType",
    "PaperSessionJobPayload",
    "ReportGenerationJobPayload",
    "TypedJobPayload",
    "WorkerJobStatus",
    "parse_job_payload",
    "parse_paper_job_payload",
    "retry_backoff",
]
