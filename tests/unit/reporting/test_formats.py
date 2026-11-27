"""One-model format consistency, determinism and HTML safety tests."""

import csv
import json
from dataclasses import replace
from io import StringIO

from app.reporting.csv_report import render_csv
from app.reporting.html_report import render_html
from app.reporting.json_report import render_json
from app.reporting.metrics import calculate_report
from app.reporting.read_models import SIMULATION_NOTICE, BacktestReportInput


def test_json_csv_and_html_use_the_same_canonical_metrics(
    report_source: BacktestReportInput,
) -> None:
    report = calculate_report(report_source)
    json_content = render_json(report)
    csv_content = render_csv(report)
    html_content = render_html(report)
    payload = json.loads(json_content)
    csv_rows = dict(csv.reader(StringIO(csv_content.decode("utf-8"))))
    html_text = html_content.decode("utf-8")

    assert payload["metrics"]["trade_count"] == 4
    assert csv_rows["metrics.trade_count"] == "4"
    assert "metrics.trade_count</th><td>4" in html_text
    assert payload["logical_report_checksum"] == csv_rows[
        "logical_report_checksum"
    ]
    assert payload["logical_report_checksum"] in html_text
    assert SIMULATION_NOTICE in json_content.decode("utf-8")
    assert SIMULATION_NOTICE in csv_content.decode("utf-8")
    assert SIMULATION_NOTICE in html_text


def test_serialisation_and_logical_checksum_are_stable(
    report_source: BacktestReportInput,
) -> None:
    first = calculate_report(report_source)
    second = calculate_report(report_source)

    assert first.logical_checksum == second.logical_checksum
    assert render_json(first) == render_json(second)
    assert render_csv(first) == render_csv(second)
    assert render_html(first) == render_html(second)


def test_static_html_escapes_dynamic_identifiers(
    report_source: BacktestReportInput,
) -> None:
    unsafe = '<script>alert("report")</script> & strategy'
    source = replace(
        report_source,
        metadata=replace(report_source.metadata, strategy_name=unsafe),
    )

    content = render_html(calculate_report(source)).decode("utf-8")

    assert unsafe not in content
    assert "&lt;script&gt;alert(&quot;" in content
    assert "&amp; strategy" in content
