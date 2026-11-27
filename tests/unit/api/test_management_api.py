"""HTTP boundary tests for Phase 14 authentication, roles and safe dispatch."""

import asyncio
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

import httpx
from fastapi import FastAPI
from pydantic import SecretStr

from app.api.auth import ManagementAuthenticator
from app.infrastructure.services.management import ManagementMutationResult
from app.main import create_app
from app.observability.health import ReadinessResult

READ_TOKEN = "unit-read-token"
OPERATOR_TOKEN = "unit-operator-token"


@dataclass(slots=True)
class FakeCommands:
    calls: list[str] = field(default_factory=list)

    def submit_dataset_import(self, **kwargs: Any) -> ManagementMutationResult:
        self.calls.append("dataset")
        payload = kwargs["payload"]
        return ManagementMutationResult(
            {"job_id": str(uuid4()), "dataset_key": payload.dataset_key, "status": "QUEUED"},
            False,
        )

    def submit_backtest(self, **_kwargs: Any) -> ManagementMutationResult:
        self.calls.append("backtest")
        return ManagementMutationResult(
            {"run_id": str(uuid4()), "job": {"status": "QUEUED"}}, False
        )

    def submit_report(self, **_kwargs: Any) -> ManagementMutationResult:
        self.calls.append("report")
        return ManagementMutationResult(
            {"job_id": str(uuid4()), "job_type": "GENERATE_REPORT", "status": "QUEUED"},
            False,
        )

    def cancel_job(self, **_kwargs: Any) -> ManagementMutationResult:
        self.calls.append("cancel")
        return ManagementMutationResult({"status": "CANCELLED"}, False)


class FakeQueries:
    def job(self, job_id: object) -> dict[str, object]:
        return {"id": str(job_id), "status": "QUEUED"}

    def backtest(self, run_id: object) -> dict[str, object]:
        return {"id": str(run_id), "status": "COMPLETED"}

    def report(self, report_id: object) -> dict[str, object]:
        return {"id": str(report_id), "status": "AVAILABLE"}

    def reports(self, run_id: object, **_page: object) -> dict[str, object]:
        return {"items": [{"run_id": str(run_id)}], "limit": 100, "offset": 0}

    def balances(self, portfolio_id: object, **_page: object) -> dict[str, object]:
        return {"items": [{"portfolio_id": str(portfolio_id), "available_amount": "1.25"}]}

    def positions(self, portfolio_id: object, **_page: object) -> dict[str, object]:
        return {"items": [{"portfolio_id": str(portfolio_id), "quantity": "0.1"}]}

    def evaluations(self, run_id: object, **_page: object) -> dict[str, object]:
        return {"items": [{"run_id": str(run_id), "outcome": "NO_SIGNAL"}]}

    def intents(self, run_id: object, **_page: object) -> dict[str, object]:
        return {"items": [{"run_id": str(run_id), "intent_type": "ENTRY_LONG"}]}

    def risk_decisions(self, run_id: object, **_page: object) -> dict[str, object]:
        return {"items": [{"run_id": str(run_id), "decision": "APPROVED"}]}

    def orders(self, run_id: object, **_page: object) -> dict[str, object]:
        return {"items": [{"run_id": str(run_id), "status": "FILLED"}]}

    def fills(self, run_id: object, **_page: object) -> dict[str, object]:
        return {"items": [{"run_id": str(run_id), "quantity": "0.1"}]}


class FakeReadiness:
    def check(self) -> ReadinessResult:
        return ReadinessResult(
            True,
            {"configuration": "ok", "database": "ok", "migrations": "ok"},
        )


class FakeUnavailableReadiness:
    def check(self) -> ReadinessResult:
        return ReadinessResult(
            False,
            {
                "configuration": "ok",
                "database": "unavailable",
                "migrations": "unavailable",
            },
        )


def _app(commands: FakeCommands | None = None, queries: object | None = None) -> FastAPI:
    application = create_app(
        authenticator=ManagementAuthenticator(
            read_token=SecretStr(READ_TOKEN),
            operator_token=SecretStr(OPERATOR_TOKEN),
            read_actor="reader-1",
            operator_actor="operator-1",
        )
    )
    application.state.command_service = commands or FakeCommands()
    application.state.query_service = queries or FakeQueries()
    application.state.readiness_service = FakeReadiness()
    return application


async def _request(
    method: str,
    path: str,
    *,
    token: str | None = None,
    headers: dict[str, str] | None = None,
    json: object | None = None,
    application: FastAPI | None = None,
) -> httpx.Response:
    request_headers = dict(headers or {})
    if token is not None:
        request_headers["Authorization"] = f"Bearer {token}"
    transport = httpx.ASGITransport(app=application or _app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.request(method, path, headers=request_headers, json=json)


def test_readiness_is_public_but_management_reads_require_authentication() -> None:
    ready = asyncio.run(_request("GET", "/health/ready"))
    missing = asyncio.run(_request("GET", f"/api/v1/jobs/{uuid4()}"))
    invalid = asyncio.run(
        _request("GET", f"/api/v1/jobs/{uuid4()}", token="invalid-token")
    )

    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
    assert missing.status_code == invalid.status_code == 401
    assert "token" not in str(invalid.json()).lower()


def test_readiness_fails_closed_without_exposing_dependency_errors() -> None:
    application = _app()
    application.state.readiness_service = FakeUnavailableReadiness()
    response = asyncio.run(_request("GET", "/health/ready", application=application))

    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"
    assert "exception" not in str(response.json()).lower()


def test_read_role_can_inspect_but_cannot_submit_jobs() -> None:
    job_id = uuid4()
    read = asyncio.run(_request("GET", f"/api/v1/jobs/{job_id}", token=READ_TOKEN))
    denied = asyncio.run(
        _request(
            "POST",
            "/api/v1/datasets/imports",
            token=READ_TOKEN,
            headers={"Idempotency-Key": "read-cannot-write"},
            json={
                "dataset_key": "phase14-dataset",
                "requested_start": "2025-01-01T00:00:00Z",
                "requested_end": "2025-01-02T00:00:00Z",
            },
        )
    )

    assert read.status_code == 200
    assert read.json()["id"] == str(job_id)
    assert denied.status_code == 403


def test_operator_submission_queues_typed_work_and_requires_idempotency() -> None:
    commands = FakeCommands()
    application = _app(commands)
    payload = {
        "dataset_key": "phase14-dataset",
        "requested_start": "2025-01-01T00:00:00Z",
        "requested_end": "2025-01-02T00:00:00Z",
    }
    missing_key = asyncio.run(
        _request(
            "POST",
            "/api/v1/datasets/imports",
            token=OPERATOR_TOKEN,
            json=payload,
            application=application,
        )
    )
    submitted = asyncio.run(
        _request(
            "POST",
            "/api/v1/datasets/imports",
            token=OPERATOR_TOKEN,
            headers={"Idempotency-Key": "dataset-submit-1"},
            json=payload,
            application=application,
        )
    )

    assert missing_key.status_code == 422
    assert submitted.status_code == 202, submitted.json()
    assert submitted.json()["resource"]["status"] == "QUEUED"
    assert commands.calls == ["dataset"]


def test_historical_inspection_routes_cover_accepted_trading_records() -> None:
    run_id = uuid4()
    portfolio_id = uuid4()
    paths = (
        f"/api/v1/backtests/{run_id}",
        f"/api/v1/backtests/{run_id}/reports",
        f"/api/v1/backtests/{run_id}/evaluations",
        f"/api/v1/backtests/{run_id}/intents",
        f"/api/v1/backtests/{run_id}/risk-decisions",
        f"/api/v1/backtests/{run_id}/orders",
        f"/api/v1/backtests/{run_id}/fills",
        f"/api/v1/portfolios/{portfolio_id}/balances",
        f"/api/v1/portfolios/{portfolio_id}/positions",
        f"/api/v1/reports/{uuid4()}",
    )

    responses = [asyncio.run(_request("GET", path, token=READ_TOKEN)) for path in paths]

    assert all(response.status_code == 200 for response in responses)


def test_backtest_and_report_submissions_are_dispatched_only_to_command_service() -> None:
    commands = FakeCommands()
    application = _app(commands)
    configuration_id = uuid4()
    run_id = uuid4()
    backtest = asyncio.run(
        _request(
            "POST",
            "/api/v1/backtests",
            token=OPERATOR_TOKEN,
            headers={"Idempotency-Key": "backtest-submit-1"},
            json={"configuration_id": str(configuration_id), "opening_quote_balance": "1000"},
            application=application,
        )
    )
    report = asyncio.run(
        _request(
            "POST",
            f"/api/v1/backtests/{run_id}/reports",
            token=OPERATOR_TOKEN,
            headers={"Idempotency-Key": "report-submit-1"},
            json={"report_format": "JSON"},
            application=application,
        )
    )

    assert backtest.status_code == report.status_code == 202, (
        backtest.json(),
        report.json(),
    )
    assert commands.calls == ["backtest", "report"]
