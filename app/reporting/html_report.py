"""Safely escaped static HTML rendering of the canonical report."""

from html import escape

from app.reporting.csv_report import flatten_payload
from app.reporting.json_report import canonical_payload
from app.reporting.read_models import SIMULATION_NOTICE, CanonicalReport


def render_html(report: CanonicalReport) -> bytes:
    """Render a self-contained non-interactive HTML metrics table."""
    rows = "".join(
        "<tr><th scope=\"row\">"
        + escape(path, quote=True)
        + "</th><td>"
        + escape(_text(value), quote=True)
        + "</td></tr>"
        for path, value in flatten_payload(canonical_payload(report))
    )
    document = (
        "<!doctype html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>Simulated Backtest Report</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:80rem;margin:2rem auto;"
        "padding:0 1rem;color:#17202a}table{border-collapse:collapse;width:100%;}"
        "th,td{border:1px solid #ccd1d1;padding:.45rem;text-align:left;vertical-align:top;}"
        "th{width:42%;background:#f4f6f7}.notice{font-weight:700;color:#922b21}</style>"
        "</head><body><main><h1>Simulated Backtest Report</h1>"
        f'<p class="notice">{escape(SIMULATION_NOTICE, quote=True)}</p>'
        "<p>This static report describes a deterministic simulation. It makes no "
        "claim about future or live performance.</p>"
        f"<table><tbody>{rows}</tbody></table>"
        "</main></body></html>\n"
    )
    return document.encode("utf-8")


def _text(value: str | int | bool | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


__all__ = ["render_html"]
