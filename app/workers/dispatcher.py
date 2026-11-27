"""Typed worker dispatch into accepted application services."""

from __future__ import annotations

from collections.abc import Callable

from pydantic import ValidationError

from app.application.models.jobs import (
    JOB_PAYLOAD_SCHEMA_VERSION,
    BacktestRunJobPayload,
    HistoricalImportJobPayload,
    JobRecord,
    JobResultReference,
    JobType,
    PaperSessionJobPayload,
    ReportGenerationJobPayload,
    parse_job_payload,
    parse_paper_job_payload,
)
from app.application.services.import_market_data import (
    HistoricalImportRequest,
    HistoricalMarketDataImportService,
)
from app.application.services.seal_dataset import HistoricalDatasetSealingService
from app.backtesting.orchestrator import BacktestOrchestrator
from app.domain.value_objects.identifiers import RunId, SessionId
from app.paper_trading.orchestrator import PaperOrchestrator
from app.reporting.service import BacktestReportingService

SafeCheckpoint = Callable[[dict[str, object] | None], None]


class JobDispatchFailure(RuntimeError):
    """Failure with a stable, non-sensitive queue rationale code."""

    def __init__(self, code: str, summary: str) -> None:
        super().__init__(summary)
        self.code = code
        self.summary = summary


class RetryableJobFailure(JobDispatchFailure):
    """A transient infrastructure failure eligible for bounded retry."""


class TerminalJobFailure(JobDispatchFailure):
    """A deterministic validation or invariant failure."""


class JobDispatcher:
    """Validate exact payload versions and dispatch only three general job types."""

    def __init__(
        self,
        *,
        historical_imports: HistoricalMarketDataImportService,
        dataset_sealing: HistoricalDatasetSealingService,
        backtests: BacktestOrchestrator,
        reports: BacktestReportingService,
    ) -> None:
        self._historical_imports = historical_imports
        self._dataset_sealing = dataset_sealing
        self._backtests = backtests
        self._reports = reports

    def dispatch(
        self,
        job: JobRecord,
        *,
        safe_checkpoint: SafeCheckpoint,
    ) -> JobResultReference:
        if job.payload_schema_version != JOB_PAYLOAD_SCHEMA_VERSION:
            raise TerminalJobFailure(
                "UNSUPPORTED_PAYLOAD_SCHEMA",
                "job payload schema is not supported",
            )
        try:
            payload = parse_job_payload(job.job_type, job.payload)
        except (ValidationError, ValueError, TypeError) as error:
            raise TerminalJobFailure(
                "INVALID_JOB_PAYLOAD",
                "job payload does not satisfy its typed contract",
            ) from error

        safe_checkpoint({"unit": "DISPATCH_START"})
        if job.job_type is JobType.IMPORT_MARKET_DATA:
            if not isinstance(payload, HistoricalImportJobPayload):
                raise TerminalJobFailure("INVALID_JOB_PAYLOAD", "import payload type mismatch")
            imported = self._historical_imports.run(
                HistoricalImportRequest(
                    dataset_key=payload.dataset_key,
                    requested_start=payload.requested_start,
                    requested_end=payload.requested_end,
                    job_id=job.job_id,
                ),
                safe_checkpoint_hook=lambda: safe_checkpoint(
                    {"unit": "IMPORT_PAGE"}
                ),
            )
            sealed = self._dataset_sealing.seal(imported.dataset_id)
            return JobResultReference(
                result_type="HISTORICAL_DATASET",
                result_id=sealed.dataset_id.value,
            )

        if job.job_type is JobType.RUN_BACKTEST:
            if not isinstance(payload, BacktestRunJobPayload):
                raise TerminalJobFailure("INVALID_JOB_PAYLOAD", "backtest payload type mismatch")
            run_id = RunId(payload.run_id)
            result = self._backtests.run(
                run_id,
                safe_boundary_hook=lambda boundary: safe_checkpoint(
                    {
                        "unit": "BACKTEST_BOUNDARY",
                        "boundary": boundary.isoformat(),
                        "run_id": str(run_id),
                    }
                ),
            )
            return JobResultReference(
                result_type="BACKTEST_RUN",
                result_id=result.run_id.value,
            )

        if job.job_type is JobType.GENERATE_REPORT:
            if not isinstance(payload, ReportGenerationJobPayload):
                raise TerminalJobFailure("INVALID_JOB_PAYLOAD", "report payload type mismatch")
            generated = self._reports.generate(
                run_id=RunId(payload.run_id),
                report_format=payload.report_format,
                created_at=job.created_at,
            )
            return JobResultReference(
                result_type="REPORT_ARTIFACT",
                result_id=generated.artifact.artifact_id.value,
            )

        raise TerminalJobFailure(
            "UNSUPPORTED_JOB_TYPE",
            "general worker cannot dispatch this job type",
        )


class PaperJobDispatcher:
    """Dispatch only explicitly started paper-session orchestration jobs."""

    def __init__(self, *, paper_sessions: PaperOrchestrator) -> None:
        self._paper_sessions = paper_sessions

    def dispatch(
        self,
        job: JobRecord,
        *,
        safe_checkpoint: SafeCheckpoint,
    ) -> JobResultReference:
        if job.payload_schema_version != JOB_PAYLOAD_SCHEMA_VERSION:
            raise TerminalJobFailure(
                "UNSUPPORTED_PAYLOAD_SCHEMA",
                "job payload schema is not supported",
            )
        try:
            payload = parse_paper_job_payload(job.job_type, job.payload)
        except (ValidationError, ValueError, TypeError) as error:
            raise TerminalJobFailure(
                "INVALID_JOB_PAYLOAD",
                "job payload does not satisfy the paper-session contract",
            ) from error
        if not isinstance(payload, PaperSessionJobPayload):
            raise TerminalJobFailure(
                "INVALID_JOB_PAYLOAD",
                "paper-session payload type mismatch",
            )
        session_id = SessionId(payload.session_id)
        safe_checkpoint(
            {"unit": "PAPER_DISPATCH_START", "session_id": str(session_id)}
        )
        result = self._paper_sessions.run(
            session_id,
            safe_boundary_hook=lambda boundary: safe_checkpoint(
                {
                    "unit": "PAPER_BOUNDARY",
                    "boundary": boundary.isoformat(),
                    "session_id": str(session_id),
                }
            ),
        )
        return JobResultReference(
            result_type="PAPER_SESSION",
            result_id=result.session_id.value,
        )


__all__ = [
    "JobDispatchFailure",
    "JobDispatcher",
    "PaperJobDispatcher",
    "RetryableJobFailure",
    "SafeCheckpoint",
    "TerminalJobFailure",
]
