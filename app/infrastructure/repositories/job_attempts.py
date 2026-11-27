"""Persistence for append-oriented PostgreSQL job-attempt evidence."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.models.jobs import (
    JobAttemptOutcome,
    JobAttemptRecord,
)
from app.domain.value_objects.identifiers import JobId
from app.domain.value_objects.time import ensure_utc
from app.infrastructure.database.mappings.contexts_jobs import JobAttemptRow

JOB_ATTEMPT_NAMESPACE = UUID("dd7dd9ca-cd36-53e8-a3ab-3b7a5e6924be")


class JobAttemptPersistenceError(RuntimeError):
    """Attempt evidence is missing or conflicts with a terminal fact."""


class SqlAlchemyJobAttemptRepository:
    """Create each claim once and finalise it once under its lease token."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def create_claim(
        self,
        *,
        job_id: JobId,
        attempt_number: int,
        lease_token: UUID,
        worker_id: str,
        started_at: datetime,
    ) -> JobAttemptRecord:
        if attempt_number < 1:
            raise ValueError("attempt number must be positive")
        if not worker_id.strip():
            raise ValueError("worker identity must not be blank")
        now = ensure_utc(started_at, "attempt start time")
        attempt_id = uuid5(
            JOB_ATTEMPT_NAMESPACE,
            f"{job_id}:{attempt_number}",
        )
        row = JobAttemptRow(
            id=attempt_id,
            job_id=job_id.value,
            attempt_number=attempt_number,
            lease_token=lease_token,
            worker_id=worker_id,
            outcome=JobAttemptOutcome.CLAIMED.value,
            started_at=now,
            last_heartbeat_at=now,
            finished_at=None,
            error_code=None,
            error_summary=None,
            error_details=None,
            checkpoint_reference=None,
        )
        self._session.add(row)
        self._session.flush()
        return self._record(row)

    def heartbeat(self, *, lease_token: UUID, heartbeat_at: datetime) -> None:
        now = ensure_utc(heartbeat_at, "attempt heartbeat time")
        row = self._session.scalar(
            select(JobAttemptRow)
            .where(
                JobAttemptRow.lease_token == lease_token,
                JobAttemptRow.outcome == JobAttemptOutcome.CLAIMED.value,
                JobAttemptRow.finished_at.is_(None),
            )
            .with_for_update()
        )
        if row is None:
            raise JobAttemptPersistenceError("active job attempt does not exist")
        row.last_heartbeat_at = now
        self._session.flush()

    def finalise(
        self,
        *,
        lease_token: UUID,
        outcome: JobAttemptOutcome,
        finished_at: datetime,
        error_code: str | None = None,
        error_summary: str | None = None,
        checkpoint_reference: dict[str, object] | None = None,
    ) -> JobAttemptRecord:
        if outcome is JobAttemptOutcome.CLAIMED:
            raise ValueError("an attempt cannot be finalised as claimed")
        now = ensure_utc(finished_at, "attempt finish time")
        row = self._session.scalar(
            select(JobAttemptRow)
            .where(
                JobAttemptRow.lease_token == lease_token,
                JobAttemptRow.outcome == JobAttemptOutcome.CLAIMED.value,
                JobAttemptRow.finished_at.is_(None),
            )
            .with_for_update()
        )
        if row is None:
            raise JobAttemptPersistenceError("active job attempt does not exist")
        row.outcome = outcome.value
        row.finished_at = now
        row.last_heartbeat_at = now
        row.error_code = error_code
        row.error_summary = error_summary
        row.checkpoint_reference = checkpoint_reference
        self._session.flush()
        return self._record(row)

    def get_by_lease(self, lease_token: UUID) -> JobAttemptRecord | None:
        row = self._session.scalar(
            select(JobAttemptRow).where(JobAttemptRow.lease_token == lease_token)
        )
        return None if row is None else self._record(row)

    @staticmethod
    def _record(row: JobAttemptRow) -> JobAttemptRecord:
        checkpoint = (
            None
            if row.checkpoint_reference is None
            else dict(row.checkpoint_reference)
        )
        return JobAttemptRecord(
            attempt_id=row.id,
            job_id=JobId(row.job_id),
            attempt_number=row.attempt_number,
            lease_token=row.lease_token,
            worker_id=row.worker_id,
            outcome=JobAttemptOutcome(row.outcome),
            started_at=row.started_at,
            last_heartbeat_at=row.last_heartbeat_at,
            finished_at=row.finished_at,
            error_code=row.error_code,
            error_summary=row.error_summary,
            checkpoint_reference=checkpoint,
        )


__all__ = [
    "JOB_ATTEMPT_NAMESPACE",
    "JobAttemptPersistenceError",
    "SqlAlchemyJobAttemptRepository",
]
