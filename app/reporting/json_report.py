"""Deterministic canonical JSON report rendering."""

import json
from dataclasses import fields
from datetime import date, datetime
from decimal import Decimal

from app.reporting.read_models import (
    REPORT_SCHEMA_VERSION,
    SIMULATION_NOTICE,
    CanonicalReport,
)

type Scalar = str | int | bool | None
type ReportValue = Scalar | dict[str, ReportValue] | list[ReportValue]


def canonical_payload(report: CanonicalReport) -> dict[str, ReportValue]:
    """Build the one format-neutral primitive report contract."""
    metadata = report.metadata
    warmup = metadata.warmup
    costs = metadata.execution_costs
    metrics: dict[str, ReportValue] = {}
    for field in fields(report.metrics):
        value = getattr(report.metrics, field.name)
        if field.name == "trades_per_utc_day":
            continue
        metrics[field.name] = _primitive(value)
    metrics["trades_per_utc_day"] = [
        {"completed_trades": count, "utc_date": day.isoformat()}
        for day, count in report.metrics.trades_per_utc_day
    ]
    return {
        "logical_report_checksum": report.logical_checksum.hex(),
        "metadata": {
            "configuration_checksum": metadata.configuration_checksum.hex(),
            "configuration_id": str(metadata.configuration_id),
            "dataset_checksum": metadata.dataset_checksum.hex(),
            "dataset_id": str(metadata.dataset_id),
            "dataset_key": metadata.dataset_key,
            "execution_cost_assumptions": {
                "adverse_slippage_rate": _decimal(costs.adverse_slippage_rate),
                "execution_delay_intervals": costs.execution_delay_intervals,
                "fee_rate": _decimal(costs.fee_rate),
                "total_spread_rate": _decimal(costs.total_spread_rate),
            },
            "report_created_at": _timestamp(metadata.report_created_at),
            "reporting_range": {
                "end_exclusive": _timestamp(metadata.reporting_end),
                "start_inclusive": _timestamp(metadata.reporting_start),
            },
            "run_id": str(metadata.run_id),
            "run_key": metadata.run_key,
            "run_result_checksum": metadata.run_result_checksum.hex(),
            "software_version": metadata.software_version,
            "strategy_name": metadata.strategy_name,
            "strategy_version": metadata.strategy_version,
            "warmup_coverage": {
                "completed": warmup.completed,
                "completed_at": _primitive(warmup.completed_at),
                "coverage_start": _timestamp(warmup.coverage_start),
                "ready_snapshot_count": warmup.ready_snapshot_count,
                "warming_snapshot_count": warmup.warming_snapshot_count,
            },
        },
        "metrics": metrics,
        "notice": SIMULATION_NOTICE,
        "report_schema_version": REPORT_SCHEMA_VERSION,
    }


def render_json(report: CanonicalReport) -> bytes:
    """Render canonical UTF-8 JSON with stable key order and no float values."""
    return (
        json.dumps(
            canonical_payload(report),
            allow_nan=False,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")


def _primitive(value: object) -> ReportValue:
    if value is None or isinstance(value, str | int | bool):
        return value
    if isinstance(value, Decimal):
        return _decimal(value)
    if isinstance(value, datetime):
        return _timestamp(value)
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"unsupported canonical report value: {type(value).__name__}")


def _decimal(value: Decimal) -> str:
    if value == 0:
        return "0"
    rendered = format(value, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


__all__ = ["ReportValue", "canonical_payload", "render_json"]
