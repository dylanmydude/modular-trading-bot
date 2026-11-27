"""Runner idempotency, resume and general-worker scope tests."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.application.models.jobs import (
    BacktestRunJobPayload,
    JobResultReference,
    WorkerJobStatus,
)
from app.domain.value_objects.identifiers import RunId
from app.infrastructure.database.mappings.contexts_jobs import JobRow
from app.reporting.read_models import ReportFormat
from app.workers.dispatcher import RetryableJobFailure
from app.workers.runner import JobRunner, WorkerRunOutcome
from tests.integration.workers.conftest import WorkerRepositoryHarness

NOW = datetime(2025, 3, 1, tzinfo=UTC)


class _MutableClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


class _StableDispatcher:
    def __init__(self, result_id: object) -> None:
        self.result_id = result_id
        self.calls = 0

    def dispatch(self, job: object, *, safe_checkpoint: object) -> JobResultReference:
        del job, safe_checkpoint
        from uuid import UUID

        if not isinstance(self.result_id, UUID):
            raise TypeError("result identity must be a UUID")
        self.calls += 1
        return JobResultReference("BACKTEST_RUN", self.result_id)


class _RestartableDispatcher:
    def __init__(self, result_id: object) -> None:
        self.result_id = result_id
        self.calls = 0
        self.committed_boundaries = 0

    def dispatch(self, job: object, *, safe_checkpoint: object) -> JobResultReference:
        del job, safe_checkpoint
        from uuid import UUID

        if not isinstance(self.result_id, UUID):
            raise TypeError("result identity must be a UUID")
        self.calls += 1
        if self.committed_boundaries == 0:
            self.committed_boundaries = 1
            raise RetryableJobFailure(
                "INTERRUPTED_AFTER_BOUNDARY",
                "transient interruption after committed boundary",
            )
        return JobResultReference("BACKTEST_RUN", self.result_id)


def _enqueue_backtest(harness: WorkerRepositoryHarness, suffix: str) -> object:
    return harness.jobs.enqueue_backtest(
        payload=BacktestRunJobPayload(run_id=uuid4()),
        unique_job_key=harness.key(suffix),
        priority=0,
        available_at=NOW,
        created_at=NOW,
    )


def test_repeated_runner_invocation_does_not_duplicate_dispatch(
    worker_repository_harness: WorkerRepositoryHarness,
) -> None:
    harness = worker_repository_harness
    _enqueue_backtest(harness, "one-dispatch")
    dispatcher = _StableDispatcher(uuid4())
    runner = JobRunner(
        jobs=harness.jobs,
        dispatcher=dispatcher,
        worker_id="runner",
        now=lambda: NOW,
    )

    first = runner.run_once()
    repeated = runner.run_once()

    assert first.outcome is WorkerRunOutcome.COMPLETED
    assert repeated.outcome is WorkerRunOutcome.IDLE
    assert dispatcher.calls == 1


def test_retry_resumes_same_backtest_job_from_committed_boundary(
    worker_repository_harness: WorkerRepositoryHarness,
) -> None:
    harness = worker_repository_harness
    queued = _enqueue_backtest(harness, "resume")
    dispatcher = _RestartableDispatcher(uuid4())
    clock = _MutableClock(NOW)
    runner = JobRunner(
        jobs=harness.jobs,
        dispatcher=dispatcher,
        worker_id="resume-runner",
        now=clock.now,
    )

    interrupted = runner.run_once()
    clock.value = NOW + timedelta(seconds=1)
    resumed = runner.run_once()

    assert interrupted.outcome is WorkerRunOutcome.RETRY_SCHEDULED
    assert resumed.outcome is WorkerRunOutcome.COMPLETED
    assert resumed.job is not None
    assert resumed.job.job_id == queued.job_id  # type: ignore[attr-defined]
    assert resumed.job.attempts == 2
    assert dispatcher.calls == 2
    assert dispatcher.committed_boundaries == 1


def test_report_enqueue_is_idempotent_per_run_and_format(
    worker_repository_harness: WorkerRepositoryHarness,
) -> None:
    harness = worker_repository_harness
    run_id = RunId(uuid4())

    first = harness.jobs.enqueue_report(
        run_id=run_id,
        report_format=ReportFormat.JSON,
        priority=0,
        available_at=NOW,
        created_at=NOW,
    )
    repeated = harness.jobs.enqueue_report(
        run_id=run_id,
        report_format=ReportFormat.JSON,
        priority=0,
        available_at=NOW,
        created_at=NOW,
    )
    html = harness.jobs.enqueue_report(
        run_id=run_id,
        report_format=ReportFormat.STATIC_HTML,
        priority=0,
        available_at=NOW,
        created_at=NOW,
    )
    harness.track(first.job_id.value)
    harness.track(html.job_id.value)

    assert repeated.job_id == first.job_id
    assert html.job_id != first.job_id


def test_general_worker_never_claims_paper_session_job(
    worker_repository_harness: WorkerRepositoryHarness,
) -> None:
    harness = worker_repository_harness
    paper_job_id = uuid4()
    with harness.session_factory() as session, session.begin():
        session.add(
            JobRow(
                id=paper_job_id,
                job_type="ORCHESTRATE_PAPER_SESSION",
                status=WorkerJobStatus.QUEUED.value,
                payload={"schema_version": 1, "paper_session_id": str(uuid4())},
                payload_schema_version=1,
                unique_job_key=harness.key("paper-session"),
                priority=1_000,
                available_at=NOW,
                claimed_by=None,
                lease_token=None,
                claimed_at=None,
                heartbeat_at=None,
                lease_expires_at=None,
                attempts=0,
                max_attempts=3,
                cancel_requested_at=None,
                error_code=None,
                error_summary=None,
                result_type=None,
                result_id=None,
                created_at=NOW,
                started_at=None,
                completed_at=None,
                updated_at=NOW,
            )
        )

    claimed = harness.jobs.claim_next(worker_id="general", now=NOW)
    assert claimed is None or claimed.job_type.value != "ORCHESTRATE_PAPER_SESSION"
    with harness.session_factory() as session:
        paper = session.get(JobRow, paper_job_id)
    assert paper is not None
    assert paper.status == WorkerJobStatus.QUEUED.value
    assert paper.attempts == 0
    assert paper.lease_token is None
