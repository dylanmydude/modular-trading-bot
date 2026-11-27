"""Deterministic flattened CSV rendering of the canonical report."""

import csv
from io import StringIO

from app.reporting.json_report import ReportValue, canonical_payload
from app.reporting.read_models import CanonicalReport


def render_csv(report: CanonicalReport) -> bytes:
    """Render every canonical scalar as an ordered path/value row."""
    output = StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(("path", "value"))
    for path, value in flatten_payload(canonical_payload(report)):
        writer.writerow((path, _text(value)))
    return output.getvalue().encode("utf-8")


def flatten_payload(
    value: ReportValue,
    prefix: str = "",
) -> tuple[tuple[str, str | int | bool | None], ...]:
    """Flatten mappings and lists without losing deterministic canonical order."""
    rows: list[tuple[str, str | int | bool | None]] = []
    if isinstance(value, dict):
        for key in sorted(value):
            path = key if not prefix else f"{prefix}.{key}"
            rows.extend(flatten_payload(value[key], path))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            rows.extend(flatten_payload(item, f"{prefix}[{index}]"))
    else:
        rows.append((prefix, value))
    return tuple(rows)


def _text(value: str | int | bool | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


__all__ = ["flatten_payload", "render_csv"]
