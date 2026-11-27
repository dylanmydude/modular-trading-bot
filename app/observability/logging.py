"""Safe deterministic JSON logging for API and worker processes."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime

from app.observability.context import (
    actor_id_context,
    correlation_id_context,
    request_id_context,
)

_SENSITIVE_KEY_PARTS = (
    "authorization",
    "credential",
    "database_url",
    "password",
    "secret",
    "token",
)
_URL_CREDENTIALS = re.compile(r"([\w+.-]+://[^:/\s]+:)[^@\s]+(@)")
_STANDARD_RECORD_KEYS = set(logging.makeLogRecord({}).__dict__)


def redact(value: object, *, key: str = "") -> object:
    """Recursively remove credential-like values and URL passwords."""
    lowered = key.lower()
    if any(part in lowered for part in _SENSITIVE_KEY_PARTS):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(item_key): redact(item, key=str(item_key)) for item_key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        return _URL_CREDENTIALS.sub(r"\1[REDACTED]\2", value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)


class JsonLogFormatter(logging.Formatter):
    """Emit one compact JSON document per event without exception traces."""

    def format(self, record: logging.LogRecord) -> str:
        event = str(redact(record.getMessage()))
        document: dict[str, object] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "severity": record.levelname,
            "service": getattr(record, "service", "api"),
            "event": event,
        }
        request_id = request_id_context.get()
        correlation_id = correlation_id_context.get()
        actor_id = actor_id_context.get()
        if request_id is not None:
            document["request_id"] = str(request_id)
        if correlation_id is not None:
            document["correlation_id"] = str(correlation_id)
        if actor_id is not None:
            document["actor_id"] = actor_id
        for item_key, item in record.__dict__.items():
            if item_key not in _STANDARD_RECORD_KEYS and item_key not in {
                "message",
                "asctime",
                "service",
            }:
                document[item_key] = redact(item, key=item_key)
        return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def configure_logging(*, level: int = logging.INFO) -> None:
    """Configure the process root logger once with the safe JSON formatter."""
    root = logging.getLogger()
    for handler in root.handlers:
        if isinstance(handler.formatter, JsonLogFormatter):
            return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLogFormatter())
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)


__all__ = ["JsonLogFormatter", "configure_logging", "redact"]
