"""Fail-closed input, correlation, redaction and safe error tests."""

import asyncio
import json
import logging
from io import StringIO
from uuid import UUID, uuid4

import httpx
from fastapi import FastAPI
from pydantic import SecretStr

from app.api.auth import ManagementAuthenticator
from app.main import create_app
from app.observability.logging import JsonLogFormatter, redact

READ_TOKEN = "observability-read-token"


class ExplodingQueries:
    def job(self, _job_id: UUID) -> dict[str, object]:
        raise RuntimeError(
            "postgresql+psycopg://operator:database-password@postgres/trading_bot"
        )


def _app() -> FastAPI:
    application = create_app(
        authenticator=ManagementAuthenticator(
            read_token=SecretStr(READ_TOKEN),
            operator_token=SecretStr("observability-operator-token"),
            read_actor="reader",
            operator_actor="operator",
        )
    )
    return application


async def _request(
    method: str,
    path: str,
    *,
    json_body: object | None = None,
    headers: dict[str, str] | None = None,
    application: FastAPI | None = None,
) -> httpx.Response:
    transport = httpx.ASGITransport(
        app=application or _app(),
        raise_app_exceptions=False,
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.request(method, path, json=json_body, headers=headers)


def test_correlation_id_is_preserved_and_request_id_is_generated() -> None:
    correlation_id = uuid4()
    response = asyncio.run(
        _request(
            "GET",
            f"/api/v1/jobs/{uuid4()}",
            headers={
                "Authorization": f"Bearer {READ_TOKEN}",
                "X-Correlation-ID": str(correlation_id),
            },
        )
    )

    assert response.headers["X-Correlation-ID"] == str(correlation_id)
    assert UUID(response.headers["X-Request-ID"])


def test_invalid_correlation_and_forbidden_input_surfaces_fail_safely() -> None:
    invalid_correlation = asyncio.run(
        _request("GET", "/health/live", headers={"X-Correlation-ID": "not-a-uuid"})
    )
    forbidden = asyncio.run(
        _request(
            "POST",
            "/api/v1/datasets/imports",
            headers={
                "Authorization": "Bearer observability-operator-token",
                "Idempotency-Key": "forbidden-input",
            },
            json_body={
                "dataset_key": "dataset",
                "requested_start": "2025-01-01T00:00:00Z",
                "requested_end": "2025-01-02T00:00:00Z",
                "url": "https://example.invalid/candles",
                "job_type": "arbitrary.module.Worker",
                "exchange_api_key": "must-not-enter",
            },
        )
    )

    assert invalid_correlation.status_code == 400
    assert forbidden.status_code == 422
    forbidden_text = str(forbidden.json())
    assert "must-not-enter" not in forbidden_text
    assert "example.invalid" not in forbidden_text


def test_unexpected_failures_return_no_trace_or_connection_details() -> None:
    application = _app()
    application.state.query_service = ExplodingQueries()
    response = asyncio.run(
        _request(
            "GET",
            f"/api/v1/jobs/{uuid4()}",
            headers={"Authorization": f"Bearer {READ_TOKEN}"},
            application=application,
        )
    )

    body = str(response.json()).lower()
    assert response.status_code == 500
    assert "password" not in body
    assert "postgresql" not in body
    assert "traceback" not in body


def test_structured_formatter_emits_json_and_redacts_sensitive_fields() -> None:
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonLogFormatter())
    logger = logging.getLogger("phase14-redaction-test")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)

    logger.info(
        "management.test",
        extra={
            "authorization": "Bearer secret-value",
            "database_url": "postgresql+psycopg://actor:password@postgres/db",
            "job_id": str(uuid4()),
        },
    )
    document = json.loads(stream.getvalue())

    assert document["event"] == "management.test"
    assert document["authorization"] == "[REDACTED]"
    assert document["database_url"] == "[REDACTED]"
    assert document["job_id"]
    assert redact({"api_token": "value"}) == {"api_token": "[REDACTED]"}


def test_openapi_contains_no_credential_or_external_order_input_surface() -> None:
    schema = _app().openapi()
    property_names: set[str] = set()

    def collect(value: object) -> None:
        if isinstance(value, dict):
            properties = value.get("properties")
            if isinstance(properties, dict):
                property_names.update(str(item) for item in properties)
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    collect(schema)
    normalised = {
        "".join(character for character in name.lower() if character.isalnum())
        for name in property_names
    }

    assert not {
        "apikey",
        "apisecret",
        "exchangecredential",
        "exchangeapikey",
        "exchangesecret",
        "password",
        "privatekey",
    } & normalised
    paths = schema["paths"]
    assert all("external" not in path for path in paths)
    assert all(
        "post" not in operations
        for path, operations in paths.items()
        if path.endswith("/orders")
    )
