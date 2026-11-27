"""Typed dispatcher tests without exercising accepted phase internals."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.application.models.jobs import (
    BacktestRunJobPayload,
    HistoricalImportJobPayload,
    JobRecord,
    JobType,
    ReportGenerationJobPayload,
    WorkerJobStatus,
)
from app.domain.value_objects.identifiers import DatasetId, JobId, ReportId, RunId
from app.reporting.read_models import ReportFormat
from app.workers.dispatcher import JobDispatcher, TerminalJobFailure

NOW = datetime(2025, 1, 1, tzinfo=UTC)


class _Imports:
    def __init__(self, dataset_id: DatasetId) -> None:
        self.dataset_id = dataset_id
        self.calls = 0

    def run(self, request: object, *, safe_checkpoint_hook: Any) -> object:
        self.calls += 1
        safe_checkpoint_hook()
        return SimpleNamespace(dataset_id=self.dataset_id)


class _Sealing:
    def __init__(self, dataset_id: DatasetId) -> None:
        self.dataset_id = dataset_id

    def seal(self, dataset_id: DatasetId) -> object:
        assert dataset_id == self.dataset_id
        return SimpleNamespace(dataset_id=dataset_id)


class _Backtests:
    def __init__(self) -> None:
        self.calls = 0

    def run(self, run_id: RunId, *, safe_boundary_hook: Any) -> object:
        self.calls += 1
        safe_boundary_hook(NOW)
        return SimpleNamespace(run_id=run_id)


class _Reports:
    def generate(self, **kwargs: object) -> object:
        del kwargs
        return SimpleNamespace(
            artifact=SimpleNamespace(artifact_id=ReportId(uuid4()))
        )


def _job(job_type: JobType, payload: dict[str, object]) -> JobRecord:
    return JobRecord(
        job_id=JobId(uuid4()),
        job_type=job_type,
        status=WorkerJobStatus.RUNNING,
        payload=payload,
        payload_schema_version=1,
        unique_job_key="worker-unit",
        priority=0,
        available_at=NOW,
        attempts=1,
        max_attempts=3,
        created_at=NOW,
        updated_at=NOW,
    )


def test_dispatches_import_and_checks_cancellation_between_pages() -> None:
    dataset_id = DatasetId(uuid4())
    imports = _Imports(dataset_id)
    checkpoints: list[dict[str, object] | None] = []
    dispatcher = JobDispatcher(
        historical_imports=imports,  # type: ignore[arg-type]
        dataset_sealing=_Sealing(dataset_id),  # type: ignore[arg-type]
        backtests=_Backtests(),  # type: ignore[arg-type]
        reports=_Reports(),  # type: ignore[arg-type]
    )
    payload = HistoricalImportJobPayload(
        dataset_key="history",
        requested_start=NOW,
        requested_end=NOW + timedelta(hours=1),
    )

    result = dispatcher.dispatch(
        _job(JobType.IMPORT_MARKET_DATA, payload.model_dump(mode="json")),
        safe_checkpoint=checkpoints.append,
    )

    assert result.result_type == "HISTORICAL_DATASET"
    assert result.result_id == dataset_id.value
    assert checkpoints == [{"unit": "DISPATCH_START"}, {"unit": "IMPORT_PAGE"}]


def test_duplicate_backtest_dispatch_uses_the_same_run_identity() -> None:
    run_id = RunId(uuid4())
    backtests = _Backtests()
    dispatcher = JobDispatcher(
        historical_imports=_Imports(DatasetId(uuid4())),  # type: ignore[arg-type]
        dataset_sealing=_Sealing(DatasetId(uuid4())),  # type: ignore[arg-type]
        backtests=backtests,  # type: ignore[arg-type]
        reports=_Reports(),  # type: ignore[arg-type]
    )
    job = _job(
        JobType.RUN_BACKTEST,
        BacktestRunJobPayload(run_id=run_id.value).model_dump(mode="json"),
    )

    first = dispatcher.dispatch(job, safe_checkpoint=lambda _reference: None)
    second = dispatcher.dispatch(job, safe_checkpoint=lambda _reference: None)

    assert first == second
    assert first.result_id == run_id.value
    assert backtests.calls == 2


def test_dispatches_one_report_and_rejects_invalid_payload() -> None:
    dispatcher = JobDispatcher(
        historical_imports=_Imports(DatasetId(uuid4())),  # type: ignore[arg-type]
        dataset_sealing=_Sealing(DatasetId(uuid4())),  # type: ignore[arg-type]
        backtests=_Backtests(),  # type: ignore[arg-type]
        reports=_Reports(),  # type: ignore[arg-type]
    )
    report_job = _job(
        JobType.GENERATE_REPORT,
        ReportGenerationJobPayload(
            run_id=uuid4(),
            report_format=ReportFormat.JSON,
        ).model_dump(mode="json"),
    )

    assert (
        dispatcher.dispatch(
            report_job,
            safe_checkpoint=lambda _reference: None,
        ).result_type
        == "REPORT_ARTIFACT"
    )
    with pytest.raises(TerminalJobFailure) as raised:
        dispatcher.dispatch(
            _job(JobType.RUN_BACKTEST, {"schema_version": 1}),
            safe_checkpoint=lambda _reference: None,
        )
    assert raised.value.code == "INVALID_JOB_PAYLOAD"
