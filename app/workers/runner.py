"""One-at-a-time worker runner with bounded retry and lease safety."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from sqlalchemy.exc import OperationalError

from app.application.models.jobs import JobRecord, JobResultReference, WorkerJobStatus
from app.application.services.import_market_data import (
    HistoricalImportConcurrencyError,
)
from app.infrastructure.market_data.binance.errors import BinanceAdapterError
from app.infrastructure.repositories.jobs import JobLeaseLostError
from app.infrastructure.services.jobs import JobQueueService
from app.workers.cancellation import (
    CancellationCheckpoint,
    JobCancellationRequested,
    JobLeaseLostAtCheckpoint,
)
from app.workers.dispatcher import RetryableJobFailure, SafeCheckpoint, TerminalJobFailure
from app.workers.heartbeat import JobHeartbeat


class WorkerRunOutcome(StrEnum):
    """Result of one bounded claim-and-dispatch attempt."""

    IDLE = "IDLE"
    COMPLETED = "COMPLETED"
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    LEASE_LOST = "LEASE_LOST"


@dataclass(frozen=True, slots=True)
class WorkerRunResult:
    """Small operational result suitable for a polling main loop."""

    outcome: WorkerRunOutcome
    job: JobRecord | None


@dataclass(frozen=True, slots=True)
class _Failure:
    retryable: bool
    code: str
    summary: str


class WorkerDispatcher(Protocol):
    """Dispatch one claimed typed job outside its claim transaction."""

    def dispatch(
        self,
        job: JobRecord,
        *,
        safe_checkpoint: SafeCheckpoint,
    ) -> JobResultReference:
        ...


class JobRunner:
    """Claim briefly, execute outside claim locks, then token-check the result."""

    def __init__(
        self,
        *,
        jobs: JobQueueService,
        dispatcher: WorkerDispatcher,
        worker_id: str,
        now: Callable[[], datetime],
        paper_only: bool = False,
    ) -> None:
        if not worker_id.strip():
            raise ValueError("worker identity must not be blank")
        self._jobs = jobs
        self._dispatcher = dispatcher
        self._worker_id = worker_id
        self._now = now
        self._paper_only = paper_only

    def run_once(self) -> WorkerRunResult:
        claim = self._jobs.claim_next_paper if self._paper_only else self._jobs.claim_next
        claimed = claim(worker_id=self._worker_id, now=self._now())
        if claimed is None:
            return WorkerRunResult(WorkerRunOutcome.IDLE, None)
        lease_token = claimed.require_lease_token()
        try:
            running = self._jobs.mark_running(
                job_id=claimed.job_id,
                lease_token=lease_token,
                now=self._now(),
            )
        except JobLeaseLostError:
            return WorkerRunResult(WorkerRunOutcome.LEASE_LOST, claimed)

        heartbeat = JobHeartbeat(
            jobs=self._jobs,
            job_id=running.job_id,
            lease_token=lease_token,
            now=self._now,
        )
        checkpoint = CancellationCheckpoint(
            jobs=self._jobs,
            job_id=running.job_id,
            lease_token=lease_token,
            now=self._now,
            heartbeat_has_lost_lease=lambda: heartbeat.has_lost_lease,
        )
        with heartbeat:
            try:
                result = self._dispatcher.dispatch(
                    running,
                    safe_checkpoint=checkpoint,
                )
                if heartbeat.has_lost_lease:
                    return WorkerRunResult(WorkerRunOutcome.LEASE_LOST, running)
                completed = self._jobs.complete(
                    job_id=running.job_id,
                    lease_token=lease_token,
                    result=result,
                    completed_at=self._now(),
                )
                return WorkerRunResult(WorkerRunOutcome.COMPLETED, completed)
            except JobCancellationRequested as error:
                return self._cancel(running, lease_token, error)
            except JobLeaseLostAtCheckpoint:
                return WorkerRunResult(WorkerRunOutcome.LEASE_LOST, running)
            except JobLeaseLostError:
                return WorkerRunResult(WorkerRunOutcome.LEASE_LOST, running)
            except Exception as error:
                return self._fail(running, lease_token, error)

    def _cancel(
        self,
        job: JobRecord,
        lease_token: UUID,
        error: JobCancellationRequested,
    ) -> WorkerRunResult:
        try:
            cancelled = self._jobs.cancel_active(
                job_id=job.job_id,
                lease_token=lease_token,
                cancelled_at=self._now(),
                checkpoint_reference=error.checkpoint_reference,
            )
        except JobLeaseLostError:
            return WorkerRunResult(WorkerRunOutcome.LEASE_LOST, job)
        return WorkerRunResult(WorkerRunOutcome.CANCELLED, cancelled)

    def _fail(
        self,
        job: JobRecord,
        lease_token: UUID,
        error: Exception,
    ) -> WorkerRunResult:
        failure = _classify_failure(error)
        try:
            if failure.retryable:
                changed = self._jobs.retry_or_fail(
                    job_id=job.job_id,
                    lease_token=lease_token,
                    error_code=failure.code,
                    error_summary=failure.summary,
                    failed_at=self._now(),
                )
                outcome = (
                    WorkerRunOutcome.FAILED
                    if changed.status is WorkerJobStatus.FAILED
                    else WorkerRunOutcome.RETRY_SCHEDULED
                )
            else:
                changed = self._jobs.fail_terminal(
                    job_id=job.job_id,
                    lease_token=lease_token,
                    error_code=failure.code,
                    error_summary=failure.summary,
                    failed_at=self._now(),
                )
                outcome = WorkerRunOutcome.FAILED
        except JobLeaseLostError:
            return WorkerRunResult(WorkerRunOutcome.LEASE_LOST, job)
        return WorkerRunResult(outcome, changed)


def _classify_failure(error: Exception) -> _Failure:
    if isinstance(error, RetryableJobFailure):
        return _Failure(True, error.code, error.summary)
    if isinstance(error, TerminalJobFailure):
        return _Failure(False, error.code, error.summary)
    if isinstance(error, BinanceAdapterError):
        return _Failure(
            error.retryable,
            f"MARKET_DATA_{error.category.value.upper()}",
            "public market-data adapter failure",
        )
    if isinstance(error, HistoricalImportConcurrencyError):
        return _Failure(
            True,
            "IMPORT_CONCURRENT_UPDATE",
            "historical import cursor changed concurrently",
        )
    if isinstance(error, OperationalError):
        return _Failure(True, "DATABASE_TRANSIENT", "transient database failure")
    if isinstance(error, OSError):
        return _Failure(True, "STORAGE_TRANSIENT", "transient artifact storage failure")
    return _Failure(
        False,
        "APPLICATION_FAILURE",
        f"terminal application failure: {type(error).__name__}",
    )


__all__ = ["JobRunner", "WorkerDispatcher", "WorkerRunOutcome", "WorkerRunResult"]
