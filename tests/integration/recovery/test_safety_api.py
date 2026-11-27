"""Authenticated and audited safety lifecycle against PostgreSQL."""

import asyncio
from dataclasses import replace
from decimal import Decimal

import httpx
from pydantic import SecretStr
from sqlalchemy import func, select

from app.api.auth import ManagementAuthenticator
from app.domain.models.intents import RiskDecisionOutcome
from app.domain.value_objects.identifiers import PortfolioId
from app.infrastructure.database.mappings.operations_audit_reporting import (
    AuditEventRow,
    KillSwitchEventRow,
)
from app.infrastructure.repositories.kill_switch import SqlAlchemyKillSwitchRepository
from app.infrastructure.repositories.paper_sessions import SqlAlchemyPaperSessionRepository
from app.infrastructure.services.kill_switch import KillSwitchService
from app.infrastructure.services.management_queries import ManagementQueryService
from app.infrastructure.services.reconciliation import ReconciliationService
from app.main import create_app
from app.risk.manager import RiskManager
from app.risk.rationale_codes import RiskRationaleCode
from tests.fixtures.risk.builders import (
    build_entry_intent,
    build_estimate,
    build_portfolio,
    build_risk_state,
    build_rules,
)
from tests.integration.paper_trading.conftest import NOW, PaperRepositoryHarness


async def request(
    app: object,
    method: str,
    path: str,
    token: str | None,
    key: str | None = None,
    body: object | None = None,
) -> httpx.Response:
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if key is not None:
        headers["Idempotency-Key"] = key
    transport = httpx.ASGITransport(app=app)  # type: ignore[arg-type]
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, headers=headers, json=body)


def test_operator_kill_lifecycle_audit_and_reset(
    paper_repository_harness: PaperRepositoryHarness,
) -> None:
    harness = paper_repository_harness
    with harness.session_factory() as session, session.begin():
        record = SqlAlchemyPaperSessionRepository(session).add_or_get(
            session_key=f"safety-api:{harness.key}",
            configuration=harness.configuration,
            opening_quote_balance=Decimal("10000"),
            created_at=NOW,
        )
    portfolio_id = record.portfolio_id.value
    app = create_app(
        engine=harness.engine,
        authenticator=ManagementAuthenticator(
            read_token=SecretStr("read-token"),
            operator_token=SecretStr("operator-token"),
            read_actor="reader",
            operator_actor="operator",
        ),
        query_service=ManagementQueryService(harness.session_factory),
    )
    app.state.kill_switch_service = KillSwitchService(harness.session_factory)
    app.state.reconciliation_service = ReconciliationService(harness.session_factory)
    base = f"/api/v1/portfolios/{portfolio_id}"
    unauthenticated = asyncio.run(
        request(
            app,
            "POST",
            base + "/kill-switch/activate",
            None,
            "activate",
            {"reason_code": "MANUAL_HALT", "reason": "operator halt"},
        )
    )
    readonly = asyncio.run(
        request(
            app,
            "POST",
            base + "/kill-switch/activate",
            "read-token",
            "activate",
            {"reason_code": "MANUAL_HALT", "reason": "operator halt"},
        )
    )
    assert unauthenticated.status_code == 401
    assert readonly.status_code == 403
    activated = asyncio.run(
        request(
            app,
            "POST",
            base + "/kill-switch/activate",
            "operator-token",
            "activate",
            {"reason_code": "MANUAL_HALT", "reason": "operator halt"},
        )
    )
    assert activated.status_code == 200, activated.text
    replay = asyncio.run(
        request(
            app,
            "POST",
            base + "/kill-switch/activate",
            "operator-token",
            "activate",
            {"reason_code": "MANUAL_HALT", "reason": "operator halt"},
        )
    )
    assert replay.json()["replayed"] is True
    state = asyncio.run(request(app, "GET", base + "/kill-switch", "read-token"))
    assert state.json()["active"] is True
    assert state.json()["activation_reason_code"] == "MANUAL_HALT"
    assert state.json()["activation_source"] == "MANUAL_API"
    activated_at = state.json()["activated_at"]
    assert activated_at is not None
    for suffix, key in (
        ("acknowledge", "ack"),
        ("reset-request", "request"),
        ("reset-approve", "approve"),
    ):
        response = asyncio.run(
            request(
                app,
                "POST",
                base + f"/kill-switch/{suffix}",
                "operator-token",
                key,
                {"reason": "state reviewed"},
            )
        )
        assert response.status_code == 200, response.text
        if suffix != "reset-approve":
            active_state = asyncio.run(request(app, "GET", base + "/kill-switch", "read-token"))
            assert active_state.json()["activation_reason"] == "operator halt"
            assert active_state.json()["activated_at"] == activated_at
    state = asyncio.run(request(app, "GET", base + "/kill-switch", "read-token"))
    assert state.json()["active"] is False
    with harness.session_factory() as session:
        reset_kill_state = SqlAlchemyKillSwitchRepository(session).state(
            PortfolioId(portfolio_id), observed_at=NOW
        )
    fixture_portfolio = build_portfolio()
    reset_kill_state = replace(reset_kill_state, portfolio_id=fixture_portfolio.portfolio_id)
    for risk_state, rationale in (
        (
            build_risk_state(daily_realised_profit_and_loss=Decimal("-200")),
            RiskRationaleCode.REJECT_DAILY_LOSS_HALT,
        ),
        (
            build_risk_state(consecutive_losing_completed_trades=3),
            RiskRationaleCode.REJECT_CONSECUTIVE_LOSS_HALT,
        ),
    ):
        decision = RiskManager().assess(
            build_entry_intent(),
            fixture_portfolio,
            build_estimate(),
            build_rules(),
            reset_kill_state,
            risk_state,
        )
        assert decision.outcome is RiskDecisionOutcome.REJECTED
        assert rationale in decision.rule_codes
    metrics = asyncio.run(request(app, "GET", "/api/v1/metrics", "read-token"))
    assert metrics.status_code == 200
    assert metrics.json()["durable_counters"]["kill_switch_activations_total"] >= 1
    assert metrics.json()["durable_counters"]["reconciliation_runs_total"] >= 1
    with harness.session_factory() as session:
        events = tuple(
            session.scalars(
                select(KillSwitchEventRow)
                .where(KillSwitchEventRow.portfolio_id == portfolio_id)
                .order_by(KillSwitchEventRow.event_sequence)
            )
        )
        assert [item.event_type for item in events] == [
            "ACTIVATED",
            "ACKNOWLEDGED",
            "RESET_REQUESTED",
            "RESET_APPROVED",
        ]
        assert all(item.audit_event_id is not None for item in events)
        audit_count = session.scalar(
            select(func.count(AuditEventRow.id)).where(AuditEventRow.target_id == portfolio_id)
        )
        assert audit_count is not None and audit_count >= 4


def test_reset_without_acknowledgement_is_rejected(
    paper_repository_harness: PaperRepositoryHarness,
) -> None:
    harness = paper_repository_harness
    with harness.session_factory() as session, session.begin():
        record = SqlAlchemyPaperSessionRepository(session).add_or_get(
            session_key=f"reset-fail:{harness.key}",
            configuration=harness.configuration,
            opening_quote_balance=Decimal("10000"),
            created_at=NOW,
        )
    app = create_app(
        engine=harness.engine,
        authenticator=ManagementAuthenticator(
            read_token=SecretStr("read-token"),
            operator_token=SecretStr("operator-token"),
            read_actor="reader",
            operator_actor="operator",
        ),
    )
    app.state.kill_switch_service = KillSwitchService(harness.session_factory)
    app.state.reconciliation_service = ReconciliationService(harness.session_factory)
    base = f"/api/v1/portfolios/{record.portfolio_id.value}/kill-switch"
    asyncio.run(
        request(
            app,
            "POST",
            base + "/activate",
            "operator-token",
            "halt",
            {"reason_code": "MANUAL_HALT", "reason": "operator halt"},
        )
    )
    failed = asyncio.run(
        request(
            app,
            "POST",
            base + "/reset-approve",
            "operator-token",
            "premature",
            {"reason": "too early"},
        )
    )
    assert failed.status_code == 409
    repeated = asyncio.run(
        request(
            app,
            "POST",
            base + "/reset-approve",
            "operator-token",
            "premature",
            {"reason": "too early"},
        )
    )
    assert repeated.status_code == 409
    with harness.session_factory() as session:
        rejected_audit = session.scalar(
            select(AuditEventRow).where(
                AuditEventRow.event_type == "KILL_SWITCH_RESET_APPROVED",
                AuditEventRow.idempotency_key == "premature",
            )
        )
        assert rejected_audit is not None
        assert rejected_audit.outcome == "REJECTED"
    for suffix, key in (("acknowledge", "ack"), ("reset-request", "request")):
        response = asyncio.run(
            request(app, "POST", base + f"/{suffix}", "operator-token", key, {"reason": "reviewed"})
        )
        assert response.status_code == 200
    with harness.session_factory() as session, session.begin():
        from app.infrastructure.database.mappings.accounting import PortfolioBalanceRow

        balance = session.scalar(
            select(PortfolioBalanceRow).where(
                PortfolioBalanceRow.portfolio_id == record.portfolio_id.value
            )
        )
        assert balance is not None
        balance.available_amount -= 1
    rejected = asyncio.run(
        request(
            app,
            "POST",
            base + "/reset-approve",
            "operator-token",
            "unsafe-approval",
            {"reason": "try reset"},
        )
    )
    assert rejected.status_code == 409
    with harness.session_factory() as session:
        events = tuple(
            session.scalars(
                select(KillSwitchEventRow).where(
                    KillSwitchEventRow.portfolio_id == record.portfolio_id.value
                )
            )
        )
        assert "RESET_REJECTED" in {event.event_type for event in events}
        assert all(event.audit_event_id is not None for event in events)
        rejection = next(event for event in events if event.event_type == "RESET_REJECTED")
        audit_event = session.get(AuditEventRow, rejection.audit_event_id)
        assert audit_event is not None
        assert audit_event.outcome == "REJECTED"


def test_reconciliation_route_requires_operator_and_records_audit(
    paper_repository_harness: PaperRepositoryHarness,
) -> None:
    harness = paper_repository_harness
    with harness.session_factory() as session, session.begin():
        record = SqlAlchemyPaperSessionRepository(session).add_or_get(
            session_key=f"reconcile-api:{harness.key}",
            configuration=harness.configuration,
            opening_quote_balance=Decimal("10000"),
            created_at=NOW,
        )
    app = create_app(
        engine=harness.engine,
        authenticator=ManagementAuthenticator(
            read_token=SecretStr("read-token"),
            operator_token=SecretStr("operator-token"),
            read_actor="reader",
            operator_actor="operator",
        ),
        query_service=ManagementQueryService(harness.session_factory),
    )
    app.state.reconciliation_service = ReconciliationService(harness.session_factory)
    base = f"/api/v1/portfolios/{record.portfolio_id.value}/reconciliations"
    assert asyncio.run(request(app, "POST", base, None, "one", {})).status_code == 401
    assert asyncio.run(request(app, "POST", base, "read-token", "one", {})).status_code == 403
    assert asyncio.run(request(app, "POST", base, "operator-token", None, {})).status_code == 422
    first = asyncio.run(request(app, "POST", base, "operator-token", "one", {}))
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "MATCHED"
    again = asyncio.run(request(app, "POST", base, "operator-token", "one", {}))
    assert again.status_code == 200
    assert again.json()["reconciliation_run_id"] == first.json()["reconciliation_run_id"]
    inspected = asyncio.run(request(app, "GET", base + "/latest", "read-token"))
    assert inspected.status_code == 200
    assert inspected.json()["status"] == "MATCHED"
    with harness.session_factory() as session:
        assert (
            session.scalar(
                select(func.count(AuditEventRow.id)).where(
                    AuditEventRow.event_type == "RECONCILIATION_TRIGGERED",
                    AuditEventRow.target_id == record.portfolio_id.value,
                )
            )
            == 1
        )
