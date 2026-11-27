"""Atomic API job, idempotency, audit and committed inspection tests."""

import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
from sqlalchemy import text

from tests.integration.api.conftest import OPERATOR_TOKEN, READ_TOKEN, ApiHarness
from tests.integration.database.conftest import (
    CONFIGURATION_ID,
    DATASET_ID,
    RULE_ID,
    RUN_ID,
)
from tests.integration.portfolio.test_accounting_transactions import apply_case


async def _request(
    harness: ApiHarness,
    method: str,
    path: str,
    *,
    token: str,
    headers: dict[str, str] | None = None,
    json: object | None = None,
) -> httpx.Response:
    request_headers = dict(headers or {})
    request_headers["Authorization"] = f"Bearer {token}"
    transport = httpx.ASGITransport(app=harness.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.request(method, path, headers=request_headers, json=json)


def test_dataset_job_submission_is_atomic_audited_and_idempotent(
    api_harness: ApiHarness,
) -> None:
    correlation_id = uuid4()
    idempotency_key = f"phase14-import-{uuid4().hex}"
    payload = {
        "dataset_key": f"phase14-{uuid4().hex}",
        "requested_start": "2025-01-01T00:00:00Z",
        "requested_end": "2025-01-02T00:00:00Z",
        "priority": 7,
    }
    headers = {
        "Idempotency-Key": idempotency_key,
        "X-Correlation-ID": str(correlation_id),
    }

    first = asyncio.run(
        _request(
            api_harness,
            "POST",
            "/api/v1/datasets/imports",
            token=OPERATOR_TOKEN,
            headers=headers,
            json=payload,
        )
    )
    replay = asyncio.run(
        _request(
            api_harness,
            "POST",
            "/api/v1/datasets/imports",
            token=OPERATOR_TOKEN,
            headers=headers,
            json=payload,
        )
    )
    conflicting = asyncio.run(
        _request(
            api_harness,
            "POST",
            "/api/v1/datasets/imports",
            token=OPERATOR_TOKEN,
            headers=headers,
            json={**payload, "requested_end": "2025-01-03T00:00:00Z"},
        )
    )

    assert first.status_code == replay.status_code == 202
    assert first.json()["replayed"] is False
    assert replay.json()["replayed"] is True
    assert replay.json()["resource"] == first.json()["resource"]
    assert conflicting.status_code == 409
    job_id = UUID(first.json()["resource"]["job_id"])
    job_count = api_harness.portfolio.connection.execute(
        text("SELECT count(*) FROM jobs WHERE id = :job_id"), {"job_id": job_id}
    ).scalar_one()
    audit = api_harness.portfolio.connection.execute(
        text(
            """
            SELECT target_id, request_id, correlation_id, metadata
            FROM audit_events
            WHERE actor_type = 'MANAGEMENT_API'
              AND actor_id = 'integration-operator'
              AND event_type = 'DATASET_IMPORT_SUBMITTED'
              AND idempotency_key = :idempotency_key
            """
        ),
        {"idempotency_key": idempotency_key},
    ).one()

    assert job_count == 1
    assert audit.target_id == job_id
    assert audit.request_id == UUID(first.headers["X-Request-ID"])
    assert audit.correlation_id == correlation_id
    assert len(audit.metadata["request_checksum"]) == 64

    inspected = asyncio.run(
        _request(
            api_harness,
            "GET",
            f"/api/v1/jobs/{job_id}",
            token=READ_TOKEN,
        )
    )
    assert inspected.status_code == 200
    assert inspected.json()["status"] == "QUEUED"
    assert "lease_token" not in inspected.json()


def test_configuration_identity_and_backtest_submission_queue_one_run(
    api_harness: ApiHarness,
) -> None:
    configuration_key = f"phase14-configuration-{uuid4().hex}"
    configuration_payload = {
        "configuration": {
            "mode": "backtest",
            "data": {"instruments": ["BTC/USDT"]},
            "instrument_rule_versions": [
                {"instrument": "BTC/USDT", "version_id": str(RULE_ID)}
            ],
            "historical_dataset_id": str(DATASET_ID),
        }
    }
    configuration = asyncio.run(
        _request(
            api_harness,
            "POST",
            "/api/v1/configurations",
            token=OPERATOR_TOKEN,
            headers={"Idempotency-Key": configuration_key},
            json=configuration_payload,
        )
    )
    configuration_replay = asyncio.run(
        _request(
            api_harness,
            "POST",
            "/api/v1/configurations",
            token=OPERATOR_TOKEN,
            headers={"Idempotency-Key": configuration_key},
            json=configuration_payload,
        )
    )

    assert configuration.status_code == configuration_replay.status_code == 201
    assert configuration_replay.json()["replayed"] is True
    configuration_id = configuration.json()["resource"]["configuration_id"]
    backtest_key = f"phase14-backtest-{uuid4().hex}"
    backtest_payload = {
        "configuration_id": configuration_id,
        "opening_quote_balance": "1000.00",
        "priority": 5,
    }
    submitted = asyncio.run(
        _request(
            api_harness,
            "POST",
            "/api/v1/backtests",
            token=OPERATOR_TOKEN,
            headers={"Idempotency-Key": backtest_key},
            json=backtest_payload,
        )
    )
    replay = asyncio.run(
        _request(
            api_harness,
            "POST",
            "/api/v1/backtests",
            token=OPERATOR_TOKEN,
            headers={"Idempotency-Key": backtest_key},
            json=backtest_payload,
        )
    )

    assert submitted.status_code == replay.status_code == 202
    assert replay.json()["resource"] == submitted.json()["resource"]
    assert replay.json()["replayed"] is True
    run_id = UUID(submitted.json()["resource"]["run_id"])
    job_id = UUID(submitted.json()["resource"]["job"]["job_id"])
    persisted = api_harness.portfolio.connection.execute(
        text(
            """
            SELECT
                (SELECT count(*) FROM backtest_runs WHERE id = :run_id) AS run_count,
                (SELECT count(*) FROM jobs WHERE id = :job_id) AS job_count,
                (SELECT count(*) FROM audit_events
                 WHERE event_type = 'BACKTEST_SUBMITTED'
                   AND idempotency_key = :key) AS audit_count
            """
        ),
        {"run_id": run_id, "job_id": job_id, "key": backtest_key},
    ).one()
    status_response = asyncio.run(
        _request(
            api_harness,
            "GET",
            f"/api/v1/backtests/{run_id}",
            token=READ_TOKEN,
        )
    )

    assert persisted.run_count == persisted.job_count == persisted.audit_count == 1
    assert status_response.status_code == 200
    assert status_response.json()["status"] == "CREATED"


def test_committed_historical_trading_state_is_inspectable(
    api_harness: ApiHarness,
) -> None:
    api_harness.portfolio.deposit()
    buy = api_harness.portfolio.prepare_buy()
    result = apply_case(api_harness.portfolio, buy)
    report_id = uuid4()
    api_harness.portfolio.connection.execute(
        text(
            """
            INSERT INTO report_artifacts
                (id, report_key, backtest_run_id, configuration_snapshot_id,
                 generation_job_id, format, status, storage_uri, content_checksum,
                 content_length_bytes, report_schema_version, metrics_summary,
                 failure_code, failure_summary, created_at, completed_at)
            VALUES
                (:id, :key, :run_id, :configuration_id, NULL, 'JSON', 'AVAILABLE',
                 'report_artifacts/test.json', decode(repeat('aa', 32), 'hex'), 10, 1,
                 '{"trade_count": 1}'::jsonb, NULL, NULL, :created_at, :created_at)
            """
        ),
        {
            "id": report_id,
            "key": f"phase14-report-{report_id}",
            "run_id": RUN_ID,
            "configuration_id": CONFIGURATION_ID,
            "created_at": datetime(2024, 1, 2, tzinfo=UTC),
        },
    )
    portfolio_id = api_harness.portfolio.portfolio_id.value
    requests = {
        "configuration": f"/api/v1/configurations/{CONFIGURATION_ID}",
        "dataset": f"/api/v1/datasets/{DATASET_ID}",
        "run": f"/api/v1/backtests/{RUN_ID}",
        "reports": f"/api/v1/backtests/{RUN_ID}/reports",
        "report": f"/api/v1/reports/{report_id}",
        "balances": f"/api/v1/portfolios/{portfolio_id}/balances",
        "positions": f"/api/v1/portfolios/{portfolio_id}/positions",
        "evaluations": f"/api/v1/backtests/{RUN_ID}/evaluations",
        "intents": f"/api/v1/backtests/{RUN_ID}/intents",
        "risk": f"/api/v1/backtests/{RUN_ID}/risk-decisions",
        "orders": f"/api/v1/backtests/{RUN_ID}/orders",
        "fills": f"/api/v1/backtests/{RUN_ID}/fills",
    }

    responses = {
        name: asyncio.run(_request(api_harness, "GET", path, token=READ_TOKEN))
        for name, path in requests.items()
    }

    assert all(response.status_code == 200 for response in responses.values())
    balances = {
        item["asset_code"]: item["available_amount"]
        for item in responses["balances"].json()["items"]
    }
    assert balances["BTC"] == "1.000000000000000000"
    assert balances["USDT"] == "899.879980000000000000"
    assert responses["positions"].json()["items"][0]["quantity"] == "1.000000000000000000"
    assert responses["evaluations"].json()["items"][0]["outcome"] == "ENTRY_PROPOSED"
    assert responses["intents"].json()["items"][0]["intent_type"] == "ENTRY_LONG"
    assert responses["risk"].json()["items"][0]["decision"] == "APPROVED"
    assert responses["orders"].json()["items"][0]["status"] == "FILLED"
    assert responses["fills"].json()["items"][0]["id"] == str(result.fill.fill_id)
    assert responses["report"].json()["status"] == "AVAILABLE"
