"""Transactional authenticated management commands for historical workflows."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from app.application.models.jobs import (
    DEFAULT_MAX_ATTEMPTS,
    BacktestRunJobPayload,
    HistoricalImportJobPayload,
    JobRecord,
    JobType,
    PaperSessionJobPayload,
    ReportGenerationJobPayload,
)
from app.application.models.management import AuthenticatedActor
from app.config.models import EffectiveConfiguration
from app.config.snapshots import ConfigurationSnapshot
from app.domain.models.state import BacktestRunStatus
from app.domain.value_objects.identifiers import ConfigurationId, JobId, RunId, SessionId
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.audit import (
    ApiAuditRecord,
    SqlAlchemyApiAuditRepository,
)
from app.infrastructure.repositories.backtesting.configuration import (
    BacktestConfigurationError,
    SqlAlchemyBacktestConfigurationRepository,
    SqlAlchemyConfigurationRepository,
    SqlAlchemyPaperConfigurationRepository,
)
from app.infrastructure.repositories.backtesting.runs import (
    BacktestRunPersistenceError,
    BacktestRunRecord,
    SqlAlchemyBacktestRunRepository,
)
from app.infrastructure.repositories.jobs import (
    JobIdentityConflictError,
    JobNotFoundError,
    SqlAlchemyJobRepository,
)
from app.infrastructure.repositories.paper_sessions import (
    PaperSessionActiveError,
    PaperSessionPersistenceError,
    PaperSessionRecord,
    SqlAlchemyPaperSessionRepository,
)
from app.paper_trading.polling import (
    DEFAULT_PRIMARY_POLL_DELAY,
    next_quarter_hour,
    quarter_hour_floor,
)
from app.reporting.read_models import ReportFormat


class ManagementCommandError(RuntimeError):
    """Base safe application command error."""


class ManagementIdempotencyConflictError(ManagementCommandError):
    """An actor reused one key with a different validated request."""


class ManagementCommandNotFoundError(ManagementCommandError):
    """A referenced committed resource does not exist."""


class ManagementInvalidStateError(ManagementCommandError):
    """A committed resource cannot accept the requested lifecycle transition."""


@dataclass(frozen=True, slots=True)
class ManagementRequestContext:
    """Authenticated request evidence required by every mutation."""

    actor: AuthenticatedActor
    request_id: UUID
    correlation_id: UUID
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class ManagementMutationResult:
    """Created or replayed logical result."""

    resource: dict[str, object]
    replayed: bool


class ManagementCommandService:
    """Atomically write domain commands, durable jobs and audit evidence."""

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._session_factory = session_factory
        self._clock = clock

    def create_configuration(
        self,
        *,
        configuration: EffectiveConfiguration,
        request_checksum: str,
        context: ManagementRequestContext,
    ) -> ManagementMutationResult:
        event_type = "CONFIGURATION_CREATED"
        with self._session_factory() as session, session.begin():
            audit = SqlAlchemyApiAuditRepository(session)
            replay = self._replay(audit, event_type, request_checksum, context)
            if replay is not None:
                return replay
            now = self._clock()
            try:
                runtime = SqlAlchemyConfigurationRepository(session).add_or_get(
                    ConfigurationSnapshot.create(configuration),
                    created_by_actor=context.actor.actor_id,
                    created_at=now,
                )
            except BacktestConfigurationError as error:
                raise ManagementCommandNotFoundError(
                    "configuration references are invalid"
                ) from error
            resource: dict[str, object] = {
                "configuration_id": str(runtime.configuration_id),
                "configuration_checksum": runtime.checksum.hex(),
            }
            self._audit(
                audit,
                event_type=event_type,
                target_type="CONFIGURATION",
                target_id=runtime.configuration_id.value,
                resource=resource,
                request_checksum=request_checksum,
                context=context,
                occurred_at=now,
            )
            return ManagementMutationResult(resource, False)

    def submit_dataset_import(
        self,
        *,
        payload: HistoricalImportJobPayload,
        priority: int,
        request_checksum: str,
        context: ManagementRequestContext,
    ) -> ManagementMutationResult:
        event_type = "DATASET_IMPORT_SUBMITTED"
        with self._session_factory() as session, session.begin():
            audit = SqlAlchemyApiAuditRepository(session)
            replay = self._replay(audit, event_type, request_checksum, context)
            if replay is not None:
                return replay
            now = self._clock()
            try:
                job = SqlAlchemyJobRepository(session).enqueue(
                    job_type=JobType.IMPORT_MARKET_DATA,
                    unique_job_key=f"dataset:{payload.dataset_key}",
                    payload=payload,
                    priority=priority,
                    available_at=now,
                    max_attempts=DEFAULT_MAX_ATTEMPTS,
                    created_at=now,
                )
            except JobIdentityConflictError as error:
                raise ManagementIdempotencyConflictError(
                    "dataset import identity conflicts"
                ) from error
            resource = self._job_resource(job)
            resource["dataset_key"] = payload.dataset_key
            self._audit(
                audit,
                event_type=event_type,
                target_type="JOB",
                target_id=job.job_id.value,
                resource=resource,
                request_checksum=request_checksum,
                context=context,
                occurred_at=now,
            )
            return ManagementMutationResult(resource, False)

    def submit_backtest(
        self,
        *,
        configuration_id: UUID,
        opening_quote_balance: Decimal,
        priority: int,
        request_checksum: str,
        context: ManagementRequestContext,
    ) -> ManagementMutationResult:
        event_type = "BACKTEST_SUBMITTED"
        with self._session_factory() as session, session.begin():
            audit = SqlAlchemyApiAuditRepository(session)
            replay = self._replay(audit, event_type, request_checksum, context)
            if replay is not None:
                return replay
            now = self._clock()
            configuration_repository = SqlAlchemyBacktestConfigurationRepository(session)
            try:
                configuration = configuration_repository.get(ConfigurationId(configuration_id))
                run = SqlAlchemyBacktestRunRepository(session).add_or_get(
                    run_key=f"api:{context.actor.actor_id}:{context.idempotency_key}",
                    configuration=configuration,
                    opening_quote_balance=opening_quote_balance,
                    created_at=now,
                )
                job = SqlAlchemyJobRepository(session).enqueue(
                    job_type=JobType.RUN_BACKTEST,
                    unique_job_key=f"backtest:{run.run_id}",
                    payload=BacktestRunJobPayload(run_id=run.run_id.value),
                    priority=priority,
                    available_at=now,
                    max_attempts=DEFAULT_MAX_ATTEMPTS,
                    created_at=now,
                )
            except (BacktestConfigurationError, BacktestRunPersistenceError) as error:
                raise ManagementCommandNotFoundError("backtest inputs are unavailable") from error
            except JobIdentityConflictError as error:
                raise ManagementIdempotencyConflictError(
                    "backtest job identity conflicts"
                ) from error
            resource = self._run_resource(run, job)
            self._audit(
                audit,
                event_type=event_type,
                target_type="BACKTEST_RUN",
                target_id=run.run_id.value,
                resource=resource,
                request_checksum=request_checksum,
                context=context,
                occurred_at=now,
            )
            return ManagementMutationResult(resource, False)

    def submit_report(
        self,
        *,
        run_id: UUID,
        report_format: ReportFormat,
        priority: int,
        request_checksum: str,
        context: ManagementRequestContext,
    ) -> ManagementMutationResult:
        event_type = "REPORT_GENERATION_SUBMITTED"
        with self._session_factory() as session, session.begin():
            audit = SqlAlchemyApiAuditRepository(session)
            replay = self._replay(audit, event_type, request_checksum, context)
            if replay is not None:
                return replay
            now = self._clock()
            try:
                run = SqlAlchemyBacktestRunRepository(session).get(RunId(run_id))
                if run.status is not BacktestRunStatus.COMPLETED:
                    raise ManagementInvalidStateError(
                        "only a completed backtest may generate reports"
                    )
                job = SqlAlchemyJobRepository(session).enqueue(
                    job_type=JobType.GENERATE_REPORT,
                    unique_job_key=f"report:{run.run_id}:{report_format.value}",
                    payload=ReportGenerationJobPayload(
                        run_id=run.run_id.value,
                        report_format=report_format,
                    ),
                    priority=priority,
                    available_at=now,
                    max_attempts=DEFAULT_MAX_ATTEMPTS,
                    created_at=now,
                )
            except BacktestRunPersistenceError as error:
                raise ManagementCommandNotFoundError("backtest run does not exist") from error
            except JobIdentityConflictError as error:
                raise ManagementIdempotencyConflictError("report job identity conflicts") from error
            resource = self._job_resource(job)
            resource.update({"run_id": str(run_id), "report_format": report_format.value})
            self._audit(
                audit,
                event_type=event_type,
                target_type="JOB",
                target_id=job.job_id.value,
                resource=resource,
                request_checksum=request_checksum,
                context=context,
                occurred_at=now,
            )
            return ManagementMutationResult(resource, False)

    def create_paper_session(
        self,
        *,
        configuration_id: UUID,
        opening_quote_balance: Decimal,
        request_checksum: str,
        context: ManagementRequestContext,
    ) -> ManagementMutationResult:
        event_type = "PAPER_SESSION_CREATED"
        with self._session_factory() as session, session.begin():
            audit = SqlAlchemyApiAuditRepository(session)
            replay = self._replay(audit, event_type, request_checksum, context)
            if replay is not None:
                return replay
            now = self._clock()
            try:
                configuration = SqlAlchemyPaperConfigurationRepository(session).get(
                    ConfigurationId(configuration_id)
                )
                paper_session = SqlAlchemyPaperSessionRepository(session).add_or_get(
                    session_key=(
                        f"api:{context.actor.actor_id}:{context.idempotency_key}"
                    ),
                    configuration=configuration,
                    opening_quote_balance=opening_quote_balance,
                    created_at=now,
                )
            except (BacktestConfigurationError, PaperSessionPersistenceError) as error:
                raise ManagementCommandNotFoundError(
                    "paper session inputs are unavailable"
                ) from error
            resource = self._paper_session_resource(paper_session)
            self._audit(
                audit,
                event_type=event_type,
                target_type="PAPER_SESSION",
                target_id=paper_session.session_id.value,
                resource=resource,
                request_checksum=request_checksum,
                context=context,
                occurred_at=now,
            )
            return ManagementMutationResult(resource, False)

    def start_paper_session(
        self,
        *,
        session_id: UUID,
        priority: int,
        request_checksum: str,
        context: ManagementRequestContext,
    ) -> ManagementMutationResult:
        event_type = "PAPER_SESSION_START_REQUESTED"
        with self._session_factory() as session, session.begin():
            audit = SqlAlchemyApiAuditRepository(session)
            replay = self._replay(audit, event_type, request_checksum, context)
            if replay is not None:
                return replay
            now = self._clock()
            identity = SessionId(session_id)
            repository = SqlAlchemyPaperSessionRepository(session)
            try:
                current = repository.get(identity, for_update=True)
                configuration = SqlAlchemyPaperConfigurationRepository(session).get(
                    current.configuration_id
                )
                job = SqlAlchemyJobRepository(session).enqueue(
                    job_type=JobType.ORCHESTRATE_PAPER_SESSION,
                    unique_job_key=f"paper-session:{identity}",
                    payload=PaperSessionJobPayload(session_id=identity.value),
                    priority=priority,
                    available_at=now,
                    max_attempts=DEFAULT_MAX_ATTEMPTS,
                    created_at=now,
                )
                first_open = quarter_hour_floor(now)
                first_poll = next_quarter_hour(now) + DEFAULT_PRIMARY_POLL_DELAY
                predicted = {
                    **self._paper_session_resource(current),
                    "status": "start_requested",
                    "poll_after": first_poll.isoformat(),
                    "job": self._job_resource(job),
                }
                audit_record = self._audit(
                    audit,
                    event_type=event_type,
                    target_type="PAPER_SESSION",
                    target_id=identity.value,
                    resource=predicted,
                    request_checksum=request_checksum,
                    context=context,
                    occurred_at=now,
                )
                started = repository.request_start(
                    identity,
                    start_audit_event_id=audit_record.audit_id,
                    first_candle_open=first_open,
                    poll_after=first_poll,
                    requested_at=now,
                    configuration=configuration,
                )
            except PaperSessionActiveError as error:
                raise ManagementInvalidStateError(str(error)) from error
            except (BacktestConfigurationError, PaperSessionPersistenceError) as error:
                raise ManagementCommandNotFoundError(
                    "paper session does not exist or cannot start"
                ) from error
            except JobIdentityConflictError as error:
                raise ManagementIdempotencyConflictError(
                    "paper-session job identity conflicts"
                ) from error
            resource = {
                **self._paper_session_resource(started),
                "job": self._job_resource(job),
            }
            if resource != predicted:
                raise ManagementIdempotencyConflictError(
                    "paper start result conflicts with its audit evidence"
                )
            return ManagementMutationResult(resource, False)

    def stop_paper_session(
        self,
        *,
        session_id: UUID,
        request_checksum: str,
        context: ManagementRequestContext,
    ) -> ManagementMutationResult:
        event_type = "PAPER_SESSION_STOP_REQUESTED"
        with self._session_factory() as session, session.begin():
            audit = SqlAlchemyApiAuditRepository(session)
            replay = self._replay(audit, event_type, request_checksum, context)
            if replay is not None:
                return replay
            now = self._clock()
            try:
                stopped = SqlAlchemyPaperSessionRepository(session).request_stop(
                    SessionId(session_id),
                    requested_at=now,
                )
            except PaperSessionPersistenceError as error:
                raise ManagementCommandNotFoundError(
                    "paper session does not exist or cannot stop"
                ) from error
            resource = self._paper_session_resource(stopped)
            self._audit(
                audit,
                event_type=event_type,
                target_type="PAPER_SESSION",
                target_id=session_id,
                resource=resource,
                request_checksum=request_checksum,
                context=context,
                occurred_at=now,
            )
            return ManagementMutationResult(resource, False)

    def cancel_job(
        self,
        *,
        job_id: UUID,
        request_checksum: str,
        context: ManagementRequestContext,
    ) -> ManagementMutationResult:
        event_type = "JOB_CANCELLATION_REQUESTED"
        with self._session_factory() as session, session.begin():
            audit = SqlAlchemyApiAuditRepository(session)
            replay = self._replay(audit, event_type, request_checksum, context)
            if replay is not None:
                return replay
            now = self._clock()
            try:
                job = SqlAlchemyJobRepository(session).request_cancellation(
                    job_id=JobId(job_id), requested_at=now
                )
            except JobNotFoundError as error:
                raise ManagementCommandNotFoundError("job does not exist") from error
            resource = self._job_resource(job)
            self._audit(
                audit,
                event_type=event_type,
                target_type="JOB",
                target_id=job.job_id.value,
                resource=resource,
                request_checksum=request_checksum,
                context=context,
                occurred_at=now,
            )
            return ManagementMutationResult(resource, False)

    @staticmethod
    def _replay(
        audit: SqlAlchemyApiAuditRepository,
        event_type: str,
        request_checksum: str,
        context: ManagementRequestContext,
    ) -> ManagementMutationResult | None:
        record = audit.find(
            event_type=event_type,
            actor_id=context.actor.actor_id,
            idempotency_key=context.idempotency_key,
        )
        if record is None:
            return None
        if record.request_checksum != request_checksum:
            raise ManagementIdempotencyConflictError(
                "idempotency key was reused with a different request"
            )
        return ManagementMutationResult(record.after_state, True)

    @staticmethod
    def _audit(
        audit: SqlAlchemyApiAuditRepository,
        *,
        event_type: str,
        target_type: str,
        target_id: UUID | None,
        resource: dict[str, object],
        request_checksum: str,
        context: ManagementRequestContext,
        occurred_at: datetime,
    ) -> ApiAuditRecord:
        record = audit.add_success(
            event_type=event_type,
            actor_id=context.actor.actor_id,
            request_id=context.request_id,
            correlation_id=context.correlation_id,
            idempotency_key=context.idempotency_key,
            target_type=target_type,
            target_id=target_id,
            request_checksum=request_checksum,
            after_state=resource,
            occurred_at=occurred_at,
        )
        if record.request_checksum != request_checksum or record.after_state != resource:
            raise ManagementIdempotencyConflictError(
                "idempotency key was concurrently reused with a different request"
            )
        return record

    @staticmethod
    def _job_resource(job: JobRecord) -> dict[str, object]:
        return {
            "job_id": str(job.job_id),
            "job_type": job.job_type.value,
            "status": job.status.value,
            "unique_job_key": job.unique_job_key,
            "priority": job.priority,
            "attempts": job.attempts,
            "max_attempts": job.max_attempts,
        }

    @classmethod
    def _run_resource(
        cls, run: BacktestRunRecord, job: JobRecord
    ) -> dict[str, object]:
        return {
            "run_id": str(run.run_id),
            "run_key": run.run_key,
            "configuration_id": str(run.configuration_id),
            "dataset_id": str(run.dataset_id),
            "portfolio_id": str(run.portfolio_id),
            "status": run.status.value,
            "job": cls._job_resource(job),
        }

    @staticmethod
    def _paper_session_resource(record: PaperSessionRecord) -> dict[str, object]:
        return {
            "session_id": str(record.session_id),
            "session_key": record.session_key,
            "configuration_id": str(record.configuration_id),
            "portfolio_id": str(record.portfolio_id),
            "status": record.status.value,
            "poll_after": (
                None if record.poll_after is None else record.poll_after.isoformat()
            ),
            "started_at": (
                None if record.started_at is None else record.started_at.isoformat()
            ),
            "stopped_at": (
                None if record.stopped_at is None else record.stopped_at.isoformat()
            ),
        }


__all__ = [
    "ManagementCommandNotFoundError",
    "ManagementCommandService",
    "ManagementIdempotencyConflictError",
    "ManagementInvalidStateError",
    "ManagementMutationResult",
    "ManagementRequestContext",
]
