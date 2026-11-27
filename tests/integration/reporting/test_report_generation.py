"""Completed-state reads, format persistence and idempotency acceptance tests."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from app.infrastructure.repositories.reports import ReportReadError
from app.reporting.artifacts import LocalReportArtifactStore
from app.reporting.read_models import ReportFormat
from app.reporting.service import BacktestReportingService
from tests.fixtures.backtesting.builders import BacktestDatabaseHarness

CREATED_AT = datetime(2024, 2, 1, tzinfo=UTC)
TRADING_TABLES = (
    "orders",
    "fills",
    "balance_ledger_entries",
    "portfolio_balances",
    "positions",
    "portfolio_snapshots",
    "trade_intents",
    "risk_decisions",
)


def test_all_formats_persist_from_one_read_model_without_trading_mutation(
    completed_reporting_harness: BacktestDatabaseHarness,
    tmp_path: Path,
) -> None:
    before = _trading_counts(completed_reporting_harness)
    service = BacktestReportingService(
        session_factory=completed_reporting_harness.session_factory,
        artifact_store=LocalReportArtifactStore(tmp_path),
    )

    generated = service.generate_all(
        run_id=completed_reporting_harness.run_id,
        created_at=CREATED_AT,
    )

    assert tuple(item.artifact.report_format for item in generated) == (
        ReportFormat.CSV,
        ReportFormat.JSON,
        ReportFormat.STATIC_HTML,
    )
    assert len({item.canonical_report.logical_checksum for item in generated}) == 1
    assert _trading_counts(completed_reporting_harness) == before
    for item in generated:
        assert item.artifact.status.value == "AVAILABLE"
        assert item.artifact.content_checksum is not None
        assert item.artifact.content_length_bytes == len(item.content)
        assert item.artifact.storage_uri is not None
        assert Path(item.artifact.storage_uri.removeprefix("file://")).read_bytes() == (
            item.content
        )
        assert b"SIMULATED BACKTEST RESULTS" in item.content
    json_report = next(
        item for item in generated if item.artifact.report_format is ReportFormat.JSON
    )
    payload = json.loads(json_report.content)
    assert payload["metadata"]["run_id"] == str(completed_reporting_harness.run_id)
    assert payload["metadata"]["dataset_id"] == str(
        completed_reporting_harness.dataset_id
    )
    assert payload["metadata"]["strategy_version"] == "1.0.0"
    assert payload["metadata"]["warmup_coverage"]["completed"] is True
    assert payload["metrics"]["trade_count"] == 1
    assert payload["metrics"]["fees"] != "0"
    assert payload["metrics"]["spread_cost"] != "0"
    assert payload["metrics"]["slippage_cost"] != "0"
    assert completed_reporting_harness.connection.execute(
        text("SELECT count(*) FROM report_artifacts")
    ).scalar_one() == 3


def test_duplicate_generation_reuses_logical_rows_and_checksums(
    completed_reporting_harness: BacktestDatabaseHarness,
    tmp_path: Path,
) -> None:
    service = BacktestReportingService(
        session_factory=completed_reporting_harness.session_factory,
        artifact_store=LocalReportArtifactStore(tmp_path),
    )
    first = service.generate_all(
        run_id=completed_reporting_harness.run_id,
        created_at=CREATED_AT,
    )
    counts_before = _artifact_counts(completed_reporting_harness)

    replay = service.generate_all(
        run_id=completed_reporting_harness.run_id,
        created_at=CREATED_AT + timedelta(days=1),
    )

    assert tuple(item.artifact.artifact_id for item in replay) == tuple(
        item.artifact.artifact_id for item in first
    )
    assert tuple(item.artifact.content_checksum for item in replay) == tuple(
        item.artifact.content_checksum for item in first
    )
    assert tuple(item.content for item in replay) == tuple(item.content for item in first)
    assert all(item.artifact.created_at == CREATED_AT for item in replay)
    assert _artifact_counts(completed_reporting_harness) == counts_before


def test_non_completed_run_is_rejected_without_artifact(
    reporting_harness: BacktestDatabaseHarness,
    tmp_path: Path,
) -> None:
    service = BacktestReportingService(
        session_factory=reporting_harness.session_factory,
        artifact_store=LocalReportArtifactStore(tmp_path),
    )

    with pytest.raises(ReportReadError, match="completed backtest"):
        service.generate(
            run_id=reporting_harness.run_id,
            report_format=ReportFormat.JSON,
            created_at=CREATED_AT,
        )

    assert reporting_harness.connection.execute(
        text("SELECT count(*) FROM report_artifacts")
    ).scalar_one() == 0


def _trading_counts(harness: BacktestDatabaseHarness) -> tuple[int, ...]:
    return tuple(
        harness.connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
        for table in TRADING_TABLES
    )


def _artifact_counts(harness: BacktestDatabaseHarness) -> tuple[int, int]:
    artifacts = harness.connection.execute(
        text("SELECT count(*) FROM report_artifacts")
    ).scalar_one()
    events = harness.connection.execute(
        text(
            """
            SELECT count(*) FROM application_events
            WHERE event_type = 'BACKTEST_REPORT_AVAILABLE'
            """
        )
    ).scalar_one()
    return artifacts, events
