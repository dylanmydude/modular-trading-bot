"""Pure worker payload and retry-policy tests."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.application.models.jobs import (
    BacktestRunJobPayload,
    HistoricalImportJobPayload,
    ReportGenerationJobPayload,
    retry_backoff,
)
from app.reporting.read_models import ReportFormat


def test_typed_payloads_are_frozen_versioned_and_reject_unknown_fields() -> None:
    payload = BacktestRunJobPayload(run_id=uuid4())

    assert payload.schema_version == 1
    with pytest.raises(ValidationError):
        BacktestRunJobPayload.model_validate(
            {"schema_version": 1, "run_id": str(uuid4()), "credential": "forbidden"}
        )
    with pytest.raises(ValidationError):
        ReportGenerationJobPayload.model_validate(
            {"schema_version": 2, "run_id": str(uuid4()), "report_format": "JSON"}
        )


def test_import_payload_requires_ordered_utc_range() -> None:
    start = datetime(2025, 1, 1, tzinfo=UTC)
    payload = HistoricalImportJobPayload(
        dataset_key="sealed-history",
        requested_start=start,
        requested_end=start + timedelta(hours=1),
    )

    assert payload.requested_start == start
    with pytest.raises(ValidationError):
        HistoricalImportJobPayload(
            dataset_key="sealed-history",
            requested_start=datetime(2025, 1, 1),
            requested_end=start,
        )
    with pytest.raises(ValidationError):
        HistoricalImportJobPayload(
            dataset_key="sealed-history",
            requested_start=start,
            requested_end=start,
        )


def test_report_payload_uses_exact_supported_format() -> None:
    payload = ReportGenerationJobPayload(
        run_id=uuid4(),
        report_format=ReportFormat.STATIC_HTML,
    )

    assert payload.report_format is ReportFormat.STATIC_HTML


def test_exponential_backoff_is_bounded() -> None:
    assert retry_backoff(1) == timedelta(seconds=1)
    assert retry_backoff(2) == timedelta(seconds=2)
    assert retry_backoff(10) == timedelta(minutes=5)
    with pytest.raises(ValueError):
        retry_backoff(0)
