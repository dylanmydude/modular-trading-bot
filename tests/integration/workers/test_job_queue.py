"""PostgreSQL queue, lease, retry, heartbeat and cancellation tests."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.application.models.jobs import (
    BacktestRunJobPayload,
    JobAttemptOutcome,
    JobRecord,
    JobResultReference,
    WorkerJobStatus,
)
from app.infrastructure.database.mappings.contexts_jobs import JobAttemptRow
from app.infrastructure.repositories.jobs import (
    JobIdentityConflictError,
    JobLeaseLostError,
)
from app.infrastructure.services.jobs import JobQueueService
from app.workers.cancellation import CancellationCheckpoint, JobCancellationRequested
from tests.integration.workers.conftest import WorkerRepositoryHarness

NOW = datetime(2025, 2, 1, tzinfo=UTC)


def _enqueue(
    harness: WorkerRepositoryHarness,
    suffix: str,
    *,
    priority: int = 0,
    max_attempts: int = 3,
    created_at: datetime = NOW,
) -> JobRecord:
    return harness.jobs.enqueue_backtest(
        payload=BacktestRunJobPayload(run_id=uuid4()),
        unique_job_key=harness.key(suffix),
        priority=priority,
        available_at=NOW,
        created_at=created_at,
        max_attempts=max_attempts,
    )


def test_two_workers_cannot_claim_the_same_job(
    worker_repository_harness: WorkerRepositoryHarness,
) -> None:
    harness = worker_repository_harness
    expected = _enqueue(harness, "one-owner")
    barrier = Barrier(3)

    def claim(worker_id: str) -> JobRecord | None:
        barrier.wait()
        return JobQueueService(harness.session_factory).claim_next(
            worker_id=worker_id,
            now=NOW,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(claim, f"worker-{index}") for index in range(2)]
        barrier.wait()
        claimed = [future.result() for future in futures]

    owners = [job for job in claimed if job is not None]
    assert len(owners) == 1
    assert owners[0].job_id == expected.job_id
    assert owners[0].attempts == 1


def test_concurrent_workers_claim_distinct_available_jobs(
    worker_repository_harness: WorkerRepositoryHarness,
) -> None:
    harness = worker_repository_harness
    _enqueue(harness, "concurrent-a")
    _enqueue(harness, "concurrent-b")
    barrier = Barrier(3)

    def claim(worker_id: str) -> JobRecord | None:
        barrier.wait()
        return JobQueueService(harness.session_factory).claim_next(
            worker_id=worker_id,
            now=NOW,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(claim, f"worker-{index}") for index in range(2)]
        barrier.wait()
        claimed = [future.result() for future in futures]

    assert all(job is not None for job in claimed)
    assert len({job.job_id for job in claimed if job is not None}) == 2


def test_claim_order_is_priority_then_availability_then_creation(
    worker_repository_harness: WorkerRepositoryHarness,
) -> None:
    harness = worker_repository_harness
    low = _enqueue(harness, "priority-low", priority=1)
    high_new = _enqueue(
        harness,
        "priority-high-new",
        priority=5,
        created_at=NOW + timedelta(seconds=2),
    )
    high_old = _enqueue(
        harness,
        "priority-high-old",
        priority=5,
        created_at=NOW + timedelta(seconds=1),
    )

    claimed = tuple(harness.jobs.claim_next(worker_id="priority-worker", now=NOW) for _ in range(3))

    assert [item.job_id for item in claimed if item is not None] == [
        high_old.job_id,
        high_new.job_id,
        low.job_id,
    ]


def test_duplicate_key_reuses_identical_job_and_rejects_conflict(
    worker_repository_harness: WorkerRepositoryHarness,
) -> None:
    harness = worker_repository_harness
    payload = BacktestRunJobPayload(run_id=uuid4())
    first = harness.jobs.enqueue_backtest(
        payload=payload,
        unique_job_key=harness.key("duplicate"),
        priority=0,
        available_at=NOW,
        created_at=NOW,
    )
    repeated = harness.jobs.enqueue_backtest(
        payload=payload,
        unique_job_key=harness.key("duplicate"),
        priority=99,
        available_at=NOW + timedelta(hours=1),
        created_at=NOW + timedelta(hours=1),
    )

    assert repeated.job_id == first.job_id
    with pytest.raises(JobIdentityConflictError):
        harness.jobs.enqueue_backtest(
            payload=BacktestRunJobPayload(run_id=uuid4()),
            unique_job_key=harness.key("duplicate"),
            priority=0,
            available_at=NOW,
            created_at=NOW,
        )


def test_heartbeat_extends_one_owner_lease_and_attempt(
    worker_repository_harness: WorkerRepositoryHarness,
) -> None:
    harness = worker_repository_harness
    _enqueue(harness, "heartbeat")
    claimed = harness.jobs.claim_next(worker_id="owner", now=NOW)
    assert claimed is not None
    token = claimed.require_lease_token()
    harness.jobs.mark_running(job_id=claimed.job_id, lease_token=token, now=NOW)

    heartbeaten = harness.jobs.heartbeat(
        job_id=claimed.job_id,
        lease_token=token,
        now=NOW + timedelta(seconds=10),
    )

    assert heartbeaten.lease_expires_at == NOW + timedelta(seconds=70)
    with harness.session_factory() as session:
        attempt = session.scalar(select(JobAttemptRow).where(JobAttemptRow.lease_token == token))
    assert attempt is not None
    assert attempt.last_heartbeat_at == NOW + timedelta(seconds=10)


def test_abandoned_recovery_retries_then_rejects_late_lease_token(
    worker_repository_harness: WorkerRepositoryHarness,
) -> None:
    harness = worker_repository_harness
    _enqueue(harness, "abandoned", max_attempts=2)
    first = harness.jobs.claim_next(worker_id="expired", now=NOW)
    assert first is not None
    old_token = first.require_lease_token()
    harness.jobs.mark_running(job_id=first.job_id, lease_token=old_token, now=NOW)

    recovered = harness.jobs.recover_abandoned(now=NOW + timedelta(seconds=61))
    assert recovered[0].status is WorkerJobStatus.RETRY_WAIT
    replacement = harness.jobs.claim_next(
        worker_id="replacement",
        now=NOW + timedelta(seconds=62),
    )
    assert replacement is not None
    assert replacement.require_lease_token() != old_token
    with pytest.raises(JobLeaseLostError):
        harness.jobs.heartbeat(
            job_id=first.job_id,
            lease_token=old_token,
            now=NOW + timedelta(seconds=63),
        )
    with harness.session_factory() as session:
        abandoned = session.scalar(
            select(JobAttemptRow).where(JobAttemptRow.lease_token == old_token)
        )
    assert abandoned is not None
    assert abandoned.outcome == JobAttemptOutcome.ABANDONED.value


def test_abandoned_final_attempt_fails_without_exceeding_budget(
    worker_repository_harness: WorkerRepositoryHarness,
) -> None:
    harness = worker_repository_harness
    _enqueue(harness, "abandoned-final", max_attempts=1)
    claimed = harness.jobs.claim_next(worker_id="expired", now=NOW)
    assert claimed is not None

    recovered = harness.jobs.recover_abandoned(now=NOW + timedelta(seconds=61))

    assert recovered[0].status is WorkerJobStatus.FAILED
    assert recovered[0].attempts == recovered[0].max_attempts == 1
    assert recovered[0].completed_at == NOW + timedelta(seconds=61)


def test_retryable_failure_uses_backoff_and_terminal_failure_does_not_retry(
    worker_repository_harness: WorkerRepositoryHarness,
) -> None:
    harness = worker_repository_harness
    _enqueue(harness, "retryable", max_attempts=2)
    first = harness.jobs.claim_next(worker_id="retry", now=NOW)
    assert first is not None
    first_token = first.require_lease_token()
    harness.jobs.mark_running(job_id=first.job_id, lease_token=first_token, now=NOW)
    retry = harness.jobs.retry_or_fail(
        job_id=first.job_id,
        lease_token=first_token,
        error_code="TRANSIENT",
        error_summary="retryable test failure",
        failed_at=NOW + timedelta(seconds=1),
    )
    assert retry.status is WorkerJobStatus.RETRY_WAIT
    assert retry.available_at == NOW + timedelta(seconds=2)
    second = harness.jobs.claim_next(
        worker_id="retry",
        now=NOW + timedelta(seconds=2),
    )
    assert second is not None
    second_token = second.require_lease_token()
    harness.jobs.mark_running(
        job_id=second.job_id,
        lease_token=second_token,
        now=NOW + timedelta(seconds=2),
    )
    exhausted = harness.jobs.retry_or_fail(
        job_id=second.job_id,
        lease_token=second_token,
        error_code="TRANSIENT",
        error_summary="retry budget exhausted",
        failed_at=NOW + timedelta(seconds=3),
    )
    assert exhausted.status is WorkerJobStatus.FAILED
    assert exhausted.attempts == 2

    _enqueue(harness, "terminal")
    terminal = harness.jobs.claim_next(worker_id="terminal", now=NOW)
    assert terminal is not None
    terminal_token = terminal.require_lease_token()
    harness.jobs.mark_running(
        job_id=terminal.job_id,
        lease_token=terminal_token,
        now=NOW,
    )
    failed = harness.jobs.fail_terminal(
        job_id=terminal.job_id,
        lease_token=terminal_token,
        error_code="INVALID",
        error_summary="deterministic validation failure",
        failed_at=NOW + timedelta(seconds=1),
    )
    assert failed.status is WorkerJobStatus.FAILED
    assert failed.attempts == 1


def test_cancellation_is_immediate_when_queued_and_cooperative_when_running(
    worker_repository_harness: WorkerRepositoryHarness,
) -> None:
    harness = worker_repository_harness
    queued = _enqueue(harness, "cancel-queued")
    cancelled = harness.jobs.request_cancellation(
        job_id=queued.job_id,
        requested_at=NOW,
    )
    assert cancelled.status is WorkerJobStatus.CANCELLED

    _enqueue(harness, "cancel-running")
    running = harness.jobs.claim_next(worker_id="cancel-owner", now=NOW)
    assert running is not None
    token = running.require_lease_token()
    running = harness.jobs.mark_running(
        job_id=running.job_id,
        lease_token=token,
        now=NOW,
    )
    requested = harness.jobs.request_cancellation(
        job_id=running.job_id,
        requested_at=NOW + timedelta(seconds=1),
    )
    assert requested.status is WorkerJobStatus.RUNNING
    checkpoint = CancellationCheckpoint(
        jobs=harness.jobs,
        job_id=running.job_id,
        lease_token=token,
        now=lambda: NOW + timedelta(seconds=1),
        heartbeat_has_lost_lease=lambda: False,
    )
    with pytest.raises(JobCancellationRequested) as raised:
        checkpoint({"unit": "BACKTEST_BOUNDARY", "boundary": NOW.isoformat()})
    final = harness.jobs.cancel_active(
        job_id=running.job_id,
        lease_token=token,
        cancelled_at=NOW + timedelta(seconds=1),
        checkpoint_reference=raised.value.checkpoint_reference,
    )
    assert final.status is WorkerJobStatus.CANCELLED


def test_completion_writes_result_only_for_current_lease(
    worker_repository_harness: WorkerRepositoryHarness,
) -> None:
    harness = worker_repository_harness
    _enqueue(harness, "result")
    claimed = harness.jobs.claim_next(worker_id="result-owner", now=NOW)
    assert claimed is not None
    token = claimed.require_lease_token()
    harness.jobs.mark_running(job_id=claimed.job_id, lease_token=token, now=NOW)
    result_id = uuid4()

    completed = harness.jobs.complete(
        job_id=claimed.job_id,
        lease_token=token,
        result=JobResultReference("BACKTEST_RUN", result_id),
        completed_at=NOW + timedelta(seconds=1),
    )

    assert completed.result == JobResultReference("BACKTEST_RUN", result_id)
    assert completed.lease_token is None
    with pytest.raises(JobLeaseLostError):
        harness.jobs.complete(
            job_id=claimed.job_id,
            lease_token=token,
            result=JobResultReference("BACKTEST_RUN", UUID(int=1)),
            completed_at=NOW + timedelta(seconds=2),
        )
