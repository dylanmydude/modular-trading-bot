"""Application transaction boundary for typed PostgreSQL jobs."""

from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID

from app.application.models.jobs import (
    DEFAULT_LEASE_DURATION,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_RETRY_BASE_DELAY,
    MAXIMUM_RETRY_DELAY,
    BacktestRunJobPayload,
    HistoricalImportJobPayload,
    JobRecord,
    JobResultReference,
    JobType,
    PaperSessionJobPayload,
    ReportGenerationJobPayload,
    TypedJobPayload,
)
from app.domain.value_objects.identifiers import JobId, RunId
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.job_attempts import (
    SqlAlchemyJobAttemptRepository,
)
from app.infrastructure.repositories.jobs import SqlAlchemyJobRepository
from app.reporting.read_models import ReportFormat


class JobQueueService:
    """Keep every queue state change in a bounded independent transaction."""

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        lease_duration: timedelta = DEFAULT_LEASE_DURATION,
        retry_base_delay: timedelta = DEFAULT_RETRY_BASE_DELAY,
        maximum_retry_delay: timedelta = MAXIMUM_RETRY_DELAY,
    ) -> None:
        if lease_duration <= timedelta(0):
            raise ValueError("lease duration must be positive")
        if retry_base_delay <= timedelta(0) or maximum_retry_delay <= timedelta(0):
            raise ValueError("retry delays must be positive")
        self._session_factory = session_factory
        self._lease_duration = lease_duration
        self._retry_base_delay = retry_base_delay
        self._maximum_retry_delay = maximum_retry_delay

    def enqueue_import(
        self,
        *,
        payload: HistoricalImportJobPayload,
        unique_job_key: str,
        priority: int,
        available_at: datetime,
        created_at: datetime,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> JobRecord:
        return self._enqueue(
            job_type=JobType.IMPORT_MARKET_DATA,
            payload=payload,
            unique_job_key=unique_job_key,
            priority=priority,
            available_at=available_at,
            created_at=created_at,
            max_attempts=max_attempts,
        )

    def enqueue_backtest(
        self,
        *,
        payload: BacktestRunJobPayload,
        unique_job_key: str,
        priority: int,
        available_at: datetime,
        created_at: datetime,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> JobRecord:
        return self._enqueue(
            job_type=JobType.RUN_BACKTEST,
            payload=payload,
            unique_job_key=unique_job_key,
            priority=priority,
            available_at=available_at,
            created_at=created_at,
            max_attempts=max_attempts,
        )

    def enqueue_report(
        self,
        *,
        run_id: RunId,
        report_format: ReportFormat,
        priority: int,
        available_at: datetime,
        created_at: datetime,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> JobRecord:
        """Create/reuse the sole logical job for a run and output format."""
        return self._enqueue(
            job_type=JobType.GENERATE_REPORT,
            payload=ReportGenerationJobPayload(
                run_id=run_id.value,
                report_format=report_format,
            ),
            unique_job_key=f"report:{run_id}:{report_format.value}",
            priority=priority,
            available_at=available_at,
            created_at=created_at,
            max_attempts=max_attempts,
        )

    def enqueue_reports(
        self,
        *,
        run_id: RunId,
        formats: tuple[ReportFormat, ...],
        priority: int,
        available_at: datetime,
        created_at: datetime,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> tuple[JobRecord, ...]:
        if not formats or len(formats) != len(set(formats)):
            raise ValueError("report formats must be non-empty and unique")
        return tuple(
            self.enqueue_report(
                run_id=run_id,
                report_format=report_format,
                priority=priority,
                available_at=available_at,
                created_at=created_at,
                max_attempts=max_attempts,
            )
            for report_format in sorted(formats, key=lambda item: item.value)
        )

    def enqueue_paper_session(
        self,
        *,
        payload: PaperSessionJobPayload,
        unique_job_key: str,
        priority: int,
        available_at: datetime,
        created_at: datetime,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> JobRecord:
        return self._enqueue(
            job_type=JobType.ORCHESTRATE_PAPER_SESSION,
            payload=payload,
            unique_job_key=unique_job_key,
            priority=priority,
            available_at=available_at,
            created_at=created_at,
            max_attempts=max_attempts,
        )

    def get(self, job_id: JobId) -> JobRecord:
        with self._session_factory() as session:
            return SqlAlchemyJobRepository(session).get(job_id)

    def claim_next(self, *, worker_id: str, now: datetime) -> JobRecord | None:
        """Claim general work and append its attempt in one short transaction."""
        with self._session_factory() as session, session.begin():
            return SqlAlchemyJobRepository(session).claim_next_general(
                worker_id=worker_id,
                now=now,
                lease_duration=self._lease_duration,
                attempts=SqlAlchemyJobAttemptRepository(session),
            )

    def claim_next_paper(self, *, worker_id: str, now: datetime) -> JobRecord | None:
        """Claim only explicitly enqueued paper-session orchestration."""
        with self._session_factory() as session, session.begin():
            return SqlAlchemyJobRepository(session).claim_next_paper(
                worker_id=worker_id,
                now=now,
                lease_duration=self._lease_duration,
                attempts=SqlAlchemyJobAttemptRepository(session),
            )

    def mark_running(
        self,
        *,
        job_id: JobId,
        lease_token: UUID,
        now: datetime,
    ) -> JobRecord:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyJobRepository(session).mark_running(
                job_id=job_id,
                lease_token=lease_token,
                now=now,
            )

    def heartbeat(
        self,
        *,
        job_id: JobId,
        lease_token: UUID,
        now: datetime,
    ) -> JobRecord:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyJobRepository(session).heartbeat(
                job_id=job_id,
                lease_token=lease_token,
                now=now,
                lease_duration=self._lease_duration,
                attempts=SqlAlchemyJobAttemptRepository(session),
            )

    def cancellation_requested(
        self,
        *,
        job_id: JobId,
        lease_token: UUID,
        now: datetime,
    ) -> bool:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyJobRepository(session).cancellation_requested(
                job_id=job_id,
                lease_token=lease_token,
                now=now,
            )

    def complete(
        self,
        *,
        job_id: JobId,
        lease_token: UUID,
        result: JobResultReference,
        completed_at: datetime,
    ) -> JobRecord:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyJobRepository(session).complete(
                job_id=job_id,
                lease_token=lease_token,
                result=result,
                completed_at=completed_at,
                attempts=SqlAlchemyJobAttemptRepository(session),
            )

    def retry_or_fail(
        self,
        *,
        job_id: JobId,
        lease_token: UUID,
        error_code: str,
        error_summary: str,
        failed_at: datetime,
        checkpoint_reference: dict[str, object] | None = None,
    ) -> JobRecord:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyJobRepository(session).retry_or_fail(
                job_id=job_id,
                lease_token=lease_token,
                error_code=error_code,
                error_summary=error_summary,
                failed_at=failed_at,
                attempts=SqlAlchemyJobAttemptRepository(session),
                base_delay=self._retry_base_delay,
                maximum_delay=self._maximum_retry_delay,
                checkpoint_reference=checkpoint_reference,
            )

    def fail_terminal(
        self,
        *,
        job_id: JobId,
        lease_token: UUID,
        error_code: str,
        error_summary: str,
        failed_at: datetime,
    ) -> JobRecord:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyJobRepository(session).fail_terminal(
                job_id=job_id,
                lease_token=lease_token,
                error_code=error_code,
                error_summary=error_summary,
                failed_at=failed_at,
                attempts=SqlAlchemyJobAttemptRepository(session),
            )

    def request_cancellation(
        self,
        *,
        job_id: JobId,
        requested_at: datetime,
    ) -> JobRecord:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyJobRepository(session).request_cancellation(
                job_id=job_id,
                requested_at=requested_at,
            )

    def cancel_active(
        self,
        *,
        job_id: JobId,
        lease_token: UUID,
        cancelled_at: datetime,
        checkpoint_reference: dict[str, object] | None = None,
    ) -> JobRecord:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyJobRepository(session).cancel_active(
                job_id=job_id,
                lease_token=lease_token,
                cancelled_at=cancelled_at,
                attempts=SqlAlchemyJobAttemptRepository(session),
                checkpoint_reference=checkpoint_reference,
            )

    def recover_abandoned(
        self,
        *,
        now: datetime,
        limit: int = 100,
    ) -> tuple[JobRecord, ...]:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyJobRepository(session).recover_expired_general(
                now=now,
                attempts=SqlAlchemyJobAttemptRepository(session),
                base_delay=self._retry_base_delay,
                maximum_delay=self._maximum_retry_delay,
                limit=limit,
            )

    def recover_abandoned_paper(
        self,
        *,
        now: datetime,
        limit: int = 100,
    ) -> tuple[JobRecord, ...]:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyJobRepository(session).recover_expired_paper(
                now=now,
                attempts=SqlAlchemyJobAttemptRepository(session),
                base_delay=self._retry_base_delay,
                maximum_delay=self._maximum_retry_delay,
                limit=limit,
            )

    def _enqueue(
        self,
        *,
        job_type: JobType,
        payload: TypedJobPayload,
        unique_job_key: str,
        priority: int,
        available_at: datetime,
        created_at: datetime,
        max_attempts: int,
    ) -> JobRecord:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyJobRepository(session).enqueue(
                job_type=job_type,
                unique_job_key=unique_job_key,
                payload=payload,
                priority=priority,
                available_at=available_at,
                max_attempts=max_attempts,
                created_at=created_at,
            )


__all__ = ["JobQueueService"]
