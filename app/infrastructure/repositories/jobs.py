"""PostgreSQL job queue with short SKIP LOCKED claim transactions."""

from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.application.models.jobs import (
    GENERAL_WORKER_JOB_TYPES,
    JOB_PAYLOAD_SCHEMA_VERSION,
    JobAttemptOutcome,
    JobRecord,
    JobResultReference,
    JobType,
    TypedJobPayload,
    WorkerJobStatus,
    retry_backoff,
)
from app.domain.value_objects.identifiers import JobId
from app.domain.value_objects.time import ensure_utc
from app.infrastructure.database.mappings.contexts_jobs import JobRow
from app.infrastructure.repositories.job_attempts import (
    SqlAlchemyJobAttemptRepository,
)

JOB_NAMESPACE = UUID("f62ceeb0-b9f0-514e-8813-c31f89fe1b6b")


class JobPersistenceError(RuntimeError):
    """Base class for queue persistence failures."""


class JobNotFoundError(JobPersistenceError):
    """The requested logical job does not exist."""


class JobIdentityConflictError(JobPersistenceError):
    """An idempotency key was reused with different immutable work."""


class JobLeaseLostError(JobPersistenceError):
    """A worker no longer owns the active lease it presented."""


class SqlAlchemyJobRepository:
    """Own mutable job projections while attempts preserve claim history."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def enqueue(
        self,
        *,
        job_type: JobType,
        unique_job_key: str,
        payload: TypedJobPayload,
        priority: int,
        available_at: datetime,
        max_attempts: int,
        created_at: datetime,
    ) -> JobRecord:
        key = unique_job_key.strip()
        if not key:
            raise ValueError("unique job key must not be blank")
        if max_attempts < 1:
            raise ValueError("maximum attempts must be positive")
        available = ensure_utc(available_at, "job availability time")
        created = ensure_utc(created_at, "job creation time")
        document = payload.model_dump(mode="json")
        job_id = JobId.from_stable_key(
            JOB_NAMESPACE,
            f"{job_type.value}:{key}",
        )
        self._session.execute(
            insert(JobRow)
            .values(
                id=job_id.value,
                job_type=job_type.value,
                status=WorkerJobStatus.QUEUED.value,
                payload=document,
                payload_schema_version=JOB_PAYLOAD_SCHEMA_VERSION,
                unique_job_key=key,
                priority=priority,
                available_at=available,
                claimed_by=None,
                lease_token=None,
                claimed_at=None,
                heartbeat_at=None,
                lease_expires_at=None,
                attempts=0,
                max_attempts=max_attempts,
                cancel_requested_at=None,
                error_code=None,
                error_summary=None,
                result_type=None,
                result_id=None,
                created_at=created,
                started_at=None,
                completed_at=None,
                updated_at=created,
            )
            .on_conflict_do_nothing(
                index_elements=(JobRow.job_type, JobRow.unique_job_key)
            )
        )
        row = self._session.scalar(
            select(JobRow).where(
                JobRow.job_type == job_type.value,
                JobRow.unique_job_key == key,
            )
        )
        if row is None:
            raise JobPersistenceError("enqueued job could not be read")
        if any(
            (
                row.id != job_id.value,
                row.payload != document,
                row.payload_schema_version != JOB_PAYLOAD_SCHEMA_VERSION,
                row.max_attempts != max_attempts,
            )
        ):
            raise JobIdentityConflictError(
                "job idempotency key has different immutable inputs"
            )
        return self._record(row)

    def get(self, job_id: JobId, *, for_update: bool = False) -> JobRecord:
        statement = select(JobRow).where(JobRow.id == job_id.value)
        if for_update:
            statement = statement.with_for_update()
        row = self._session.scalar(statement)
        if row is None:
            raise JobNotFoundError("job does not exist")
        return self._record(row)

    def claim_next_general(
        self,
        *,
        worker_id: str,
        now: datetime,
        lease_duration: timedelta,
        attempts: SqlAlchemyJobAttemptRepository,
    ) -> JobRecord | None:
        return self._claim_next(
            job_types=GENERAL_WORKER_JOB_TYPES,
            worker_id=worker_id,
            now=now,
            lease_duration=lease_duration,
            attempts=attempts,
        )

    def claim_next_paper(
        self,
        *,
        worker_id: str,
        now: datetime,
        lease_duration: timedelta,
        attempts: SqlAlchemyJobAttemptRepository,
    ) -> JobRecord | None:
        """Claim only explicitly queued paper-session work."""
        return self._claim_next(
            job_types=(JobType.ORCHESTRATE_PAPER_SESSION,),
            worker_id=worker_id,
            now=now,
            lease_duration=lease_duration,
            attempts=attempts,
        )

    def _claim_next(
        self,
        *,
        job_types: tuple[JobType, ...],
        worker_id: str,
        now: datetime,
        lease_duration: timedelta,
        attempts: SqlAlchemyJobAttemptRepository,
    ) -> JobRecord | None:
        worker = worker_id.strip()
        if not worker:
            raise ValueError("worker identity must not be blank")
        claimed_at = ensure_utc(now, "job claim time")
        if lease_duration <= timedelta(0):
            raise ValueError("lease duration must be positive")
        row = self._session.scalar(
            select(JobRow)
            .where(
                JobRow.job_type.in_(tuple(item.value for item in job_types)),
                JobRow.status.in_(
                    (
                        WorkerJobStatus.QUEUED.value,
                        WorkerJobStatus.RETRY_WAIT.value,
                    )
                ),
                JobRow.available_at <= claimed_at,
                JobRow.attempts < JobRow.max_attempts,
                JobRow.cancel_requested_at.is_(None),
            )
            .order_by(
                JobRow.priority.desc(),
                JobRow.available_at,
                JobRow.created_at,
                JobRow.id,
            )
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if row is None:
            return None
        lease_token = uuid4()
        row.status = WorkerJobStatus.CLAIMED.value
        row.claimed_by = worker
        row.lease_token = lease_token
        row.claimed_at = claimed_at
        row.heartbeat_at = claimed_at
        row.lease_expires_at = claimed_at + lease_duration
        row.attempts += 1
        row.started_at = row.started_at or claimed_at
        row.updated_at = claimed_at
        attempts.create_claim(
            job_id=JobId(row.id),
            attempt_number=row.attempts,
            lease_token=lease_token,
            worker_id=worker,
            started_at=claimed_at,
        )
        self._session.flush()
        return self._record(row)

    def mark_running(
        self,
        *,
        job_id: JobId,
        lease_token: UUID,
        now: datetime,
    ) -> JobRecord:
        changed_at = ensure_utc(now, "job running time")
        row = self._require_active_lease(
            job_id=job_id,
            lease_token=lease_token,
            now=changed_at,
            statuses=(WorkerJobStatus.CLAIMED,),
        )
        row.status = WorkerJobStatus.RUNNING.value
        row.updated_at = changed_at
        self._session.flush()
        return self._record(row)

    def heartbeat(
        self,
        *,
        job_id: JobId,
        lease_token: UUID,
        now: datetime,
        lease_duration: timedelta,
        attempts: SqlAlchemyJobAttemptRepository,
    ) -> JobRecord:
        heartbeat_at = ensure_utc(now, "job heartbeat time")
        if lease_duration <= timedelta(0):
            raise ValueError("lease duration must be positive")
        row = self._require_active_lease(
            job_id=job_id,
            lease_token=lease_token,
            now=heartbeat_at,
            statuses=(WorkerJobStatus.CLAIMED, WorkerJobStatus.RUNNING),
        )
        if row.heartbeat_at is not None and heartbeat_at < row.heartbeat_at:
            raise ValueError("job heartbeat cannot move backwards")
        row.heartbeat_at = heartbeat_at
        row.lease_expires_at = heartbeat_at + lease_duration
        row.updated_at = heartbeat_at
        attempts.heartbeat(lease_token=lease_token, heartbeat_at=heartbeat_at)
        self._session.flush()
        return self._record(row)

    def cancellation_requested(
        self,
        *,
        job_id: JobId,
        lease_token: UUID,
        now: datetime,
    ) -> bool:
        checked_at = ensure_utc(now, "cancellation check time")
        row = self._require_active_lease(
            job_id=job_id,
            lease_token=lease_token,
            now=checked_at,
            statuses=(WorkerJobStatus.CLAIMED, WorkerJobStatus.RUNNING),
        )
        return row.cancel_requested_at is not None

    def complete(
        self,
        *,
        job_id: JobId,
        lease_token: UUID,
        result: JobResultReference,
        completed_at: datetime,
        attempts: SqlAlchemyJobAttemptRepository,
    ) -> JobRecord:
        now = ensure_utc(completed_at, "job completion time")
        row = self._require_active_lease(
            job_id=job_id,
            lease_token=lease_token,
            now=now,
            statuses=(WorkerJobStatus.RUNNING,),
        )
        attempts.finalise(
            lease_token=lease_token,
            outcome=JobAttemptOutcome.COMPLETED,
            finished_at=now,
        )
        row.status = WorkerJobStatus.COMPLETED.value
        row.result_type = result.result_type
        row.result_id = result.result_id
        row.error_code = None
        row.error_summary = None
        row.completed_at = now
        row.updated_at = now
        self._clear_lease(row)
        self._session.flush()
        return self._record(row)

    def retry_or_fail(
        self,
        *,
        job_id: JobId,
        lease_token: UUID,
        error_code: str,
        error_summary: str,
        failed_at: datetime,
        attempts: SqlAlchemyJobAttemptRepository,
        base_delay: timedelta,
        maximum_delay: timedelta,
        checkpoint_reference: dict[str, object] | None = None,
    ) -> JobRecord:
        now = ensure_utc(failed_at, "retryable failure time")
        row = self._require_active_lease(
            job_id=job_id,
            lease_token=lease_token,
            now=now,
            statuses=(WorkerJobStatus.CLAIMED, WorkerJobStatus.RUNNING),
        )
        attempts.finalise(
            lease_token=lease_token,
            outcome=JobAttemptOutcome.RETRYABLE_FAILURE,
            finished_at=now,
            error_code=error_code,
            error_summary=error_summary,
            checkpoint_reference=checkpoint_reference,
        )
        row.error_code = error_code
        row.error_summary = error_summary
        row.updated_at = now
        self._clear_lease(row)
        if row.attempts >= row.max_attempts:
            row.status = WorkerJobStatus.FAILED.value
            row.completed_at = now
        else:
            row.status = WorkerJobStatus.RETRY_WAIT.value
            row.available_at = now + retry_backoff(
                row.attempts,
                base_delay=base_delay,
                maximum_delay=maximum_delay,
            )
        self._session.flush()
        return self._record(row)

    def fail_terminal(
        self,
        *,
        job_id: JobId,
        lease_token: UUID,
        error_code: str,
        error_summary: str,
        failed_at: datetime,
        attempts: SqlAlchemyJobAttemptRepository,
    ) -> JobRecord:
        now = ensure_utc(failed_at, "terminal failure time")
        row = self._require_active_lease(
            job_id=job_id,
            lease_token=lease_token,
            now=now,
            statuses=(WorkerJobStatus.CLAIMED, WorkerJobStatus.RUNNING),
        )
        attempts.finalise(
            lease_token=lease_token,
            outcome=JobAttemptOutcome.TERMINAL_FAILURE,
            finished_at=now,
            error_code=error_code,
            error_summary=error_summary,
        )
        row.status = WorkerJobStatus.FAILED.value
        row.error_code = error_code
        row.error_summary = error_summary
        row.completed_at = now
        row.updated_at = now
        self._clear_lease(row)
        self._session.flush()
        return self._record(row)

    def cancel_active(
        self,
        *,
        job_id: JobId,
        lease_token: UUID,
        cancelled_at: datetime,
        attempts: SqlAlchemyJobAttemptRepository,
        checkpoint_reference: dict[str, object] | None = None,
    ) -> JobRecord:
        now = ensure_utc(cancelled_at, "job cancellation time")
        row = self._require_active_lease(
            job_id=job_id,
            lease_token=lease_token,
            now=now,
            statuses=(WorkerJobStatus.CLAIMED, WorkerJobStatus.RUNNING),
        )
        attempts.finalise(
            lease_token=lease_token,
            outcome=JobAttemptOutcome.CANCELLED,
            finished_at=now,
            checkpoint_reference=checkpoint_reference,
        )
        row.status = WorkerJobStatus.CANCELLED.value
        row.completed_at = now
        row.updated_at = now
        self._clear_lease(row)
        self._session.flush()
        return self._record(row)

    def request_cancellation(
        self,
        *,
        job_id: JobId,
        requested_at: datetime,
    ) -> JobRecord:
        now = ensure_utc(requested_at, "cancellation request time")
        row = self._session.scalar(
            select(JobRow).where(JobRow.id == job_id.value).with_for_update()
        )
        if row is None:
            raise JobNotFoundError("job does not exist")
        if row.status in {
            WorkerJobStatus.COMPLETED.value,
            WorkerJobStatus.FAILED.value,
            WorkerJobStatus.CANCELLED.value,
        }:
            return self._record(row)
        row.cancel_requested_at = row.cancel_requested_at or now
        row.updated_at = now
        if row.status in {
            WorkerJobStatus.QUEUED.value,
            WorkerJobStatus.RETRY_WAIT.value,
            WorkerJobStatus.CANCEL_REQUESTED.value,
        }:
            row.status = WorkerJobStatus.CANCELLED.value
            row.completed_at = now
            self._clear_lease(row)
        self._session.flush()
        return self._record(row)

    def recover_expired_general(
        self,
        *,
        now: datetime,
        attempts: SqlAlchemyJobAttemptRepository,
        base_delay: timedelta,
        maximum_delay: timedelta,
        limit: int = 100,
    ) -> tuple[JobRecord, ...]:
        return self._recover_expired(
            job_types=GENERAL_WORKER_JOB_TYPES,
            now=now,
            attempts=attempts,
            base_delay=base_delay,
            maximum_delay=maximum_delay,
            limit=limit,
        )

    def recover_expired_paper(
        self,
        *,
        now: datetime,
        attempts: SqlAlchemyJobAttemptRepository,
        base_delay: timedelta,
        maximum_delay: timedelta,
        limit: int = 100,
    ) -> tuple[JobRecord, ...]:
        return self._recover_expired(
            job_types=(JobType.ORCHESTRATE_PAPER_SESSION,),
            now=now,
            attempts=attempts,
            base_delay=base_delay,
            maximum_delay=maximum_delay,
            limit=limit,
        )

    def _recover_expired(
        self,
        *,
        job_types: tuple[JobType, ...],
        now: datetime,
        attempts: SqlAlchemyJobAttemptRepository,
        base_delay: timedelta,
        maximum_delay: timedelta,
        limit: int,
    ) -> tuple[JobRecord, ...]:
        recovered_at = ensure_utc(now, "abandoned-job recovery time")
        if limit < 1:
            raise ValueError("recovery limit must be positive")
        rows = tuple(
            self._session.scalars(
                select(JobRow)
                .where(
                    JobRow.job_type.in_(tuple(item.value for item in job_types)),
                    JobRow.status.in_(
                        (
                            WorkerJobStatus.CLAIMED.value,
                            WorkerJobStatus.RUNNING.value,
                        )
                    ),
                    JobRow.lease_expires_at <= recovered_at,
                )
                .order_by(JobRow.lease_expires_at, JobRow.created_at, JobRow.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        records: list[JobRecord] = []
        for row in rows:
            lease_token = row.lease_token
            if lease_token is None:
                raise JobPersistenceError("leased job is missing its lease token")
            attempts.finalise(
                lease_token=lease_token,
                outcome=JobAttemptOutcome.ABANDONED,
                finished_at=recovered_at,
                error_code="JOB_LEASE_EXPIRED",
                error_summary="worker heartbeat lease expired",
            )
            row.error_code = "JOB_LEASE_EXPIRED"
            row.error_summary = "worker heartbeat lease expired"
            row.updated_at = recovered_at
            self._clear_lease(row)
            if row.attempts >= row.max_attempts:
                row.status = WorkerJobStatus.FAILED.value
                row.completed_at = recovered_at
            elif row.cancel_requested_at is not None:
                row.status = WorkerJobStatus.CANCELLED.value
                row.completed_at = recovered_at
            else:
                row.status = WorkerJobStatus.RETRY_WAIT.value
                row.available_at = recovered_at + retry_backoff(
                    row.attempts,
                    base_delay=base_delay,
                    maximum_delay=maximum_delay,
                )
            records.append(self._record(row))
        self._session.flush()
        return tuple(records)

    def _require_active_lease(
        self,
        *,
        job_id: JobId,
        lease_token: UUID,
        now: datetime,
        statuses: tuple[WorkerJobStatus, ...],
    ) -> JobRow:
        row = self._session.scalar(
            select(JobRow)
            .where(
                JobRow.id == job_id.value,
                JobRow.lease_token == lease_token,
                JobRow.status.in_(tuple(item.value for item in statuses)),
            )
            .with_for_update()
        )
        if (
            row is None
            or row.lease_expires_at is None
            or row.lease_expires_at <= now
        ):
            raise JobLeaseLostError("job lease is missing, replaced or expired")
        return row

    @staticmethod
    def _clear_lease(row: JobRow) -> None:
        row.claimed_by = None
        row.lease_token = None
        row.claimed_at = None
        row.heartbeat_at = None
        row.lease_expires_at = None

    @staticmethod
    def _record(row: JobRow) -> JobRecord:
        result = (
            None
            if row.result_type is None or row.result_id is None
            else JobResultReference(row.result_type, row.result_id)
        )
        return JobRecord(
            job_id=JobId(row.id),
            job_type=JobType(row.job_type),
            status=WorkerJobStatus(row.status),
            payload=dict(row.payload),
            payload_schema_version=row.payload_schema_version,
            unique_job_key=row.unique_job_key,
            priority=row.priority,
            available_at=row.available_at,
            attempts=row.attempts,
            max_attempts=row.max_attempts,
            created_at=row.created_at,
            updated_at=row.updated_at,
            claimed_by=row.claimed_by,
            lease_token=row.lease_token,
            claimed_at=row.claimed_at,
            heartbeat_at=row.heartbeat_at,
            lease_expires_at=row.lease_expires_at,
            cancel_requested_at=row.cancel_requested_at,
            started_at=row.started_at,
            completed_at=row.completed_at,
            error_code=row.error_code,
            error_summary=row.error_summary,
            result=result,
        )


__all__ = [
    "JOB_NAMESPACE",
    "JobIdentityConflictError",
    "JobLeaseLostError",
    "JobNotFoundError",
    "JobPersistenceError",
    "SqlAlchemyJobRepository",
]
