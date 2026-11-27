from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import select

from app.domain.value_objects.identifiers import PortfolioId
from app.infrastructure.database.mappings.contexts_jobs import PaperPortfolioRow
from app.infrastructure.database.mappings.operations_audit_reporting import (
    KillSwitchEventRow,
    ReconciliationRunRow,
)
from app.infrastructure.repositories.kill_switch import (
    KillSwitchStateError,
    SqlAlchemyKillSwitchRepository,
)
from app.infrastructure.repositories.paper_sessions import SqlAlchemyPaperSessionRepository
from app.infrastructure.services.reconciliation import ReconciliationService
from app.infrastructure.services.recovery import RecoveryCoordinator
from tests.integration.paper_trading.conftest import NOW, PaperRepositoryHarness


def make_portfolio(harness: PaperRepositoryHarness) -> str:
    with harness.session_factory() as session, session.begin():
        record = SqlAlchemyPaperSessionRepository(session).add_or_get(
            session_key=f"phase16:{harness.key}",
            configuration=harness.configuration,
            opening_quote_balance=Decimal("10000"),
            created_at=NOW,
        )
        return str(record.portfolio_id.value)


def test_persisted_reconciliation_matches_and_replays(
    paper_repository_harness: PaperRepositoryHarness,
) -> None:
    harness = paper_repository_harness
    portfolio_id = UUID(make_portfolio(harness))
    service = ReconciliationService(harness.session_factory)
    first = service.reconcile(
        portfolio_id=portfolio_id, trigger="STARTUP", key=f"startup:{harness.key}"
    )
    second = service.reconcile(
        portfolio_id=portfolio_id, trigger="STARTUP", key=f"startup:{harness.key}"
    )
    assert first.status == second.status == "MATCHED"
    assert first.run_id == second.run_id
    with harness.session_factory() as session:
        assert session.get(ReconciliationRunRow, first.run_id) is not None
        portfolio = session.get(PaperPortfolioRow, portfolio_id)
        assert portfolio is not None
        assert portfolio.kill_switch_active is False


def test_repeated_recovery_reuses_same_reconciliation_run(
    paper_repository_harness: PaperRepositoryHarness,
) -> None:
    harness = paper_repository_harness
    portfolio_id = UUID(make_portfolio(harness))
    coordinator = RecoveryCoordinator(harness.session_factory)
    first = coordinator.recover(portfolio_id=portfolio_id)
    second = coordinator.recover(portfolio_id=portfolio_id)
    assert first.reconciliation_run_id == second.reconciliation_run_id
    with harness.session_factory() as session:
        runs = session.scalars(
            select(ReconciliationRunRow).where(
                ReconciliationRunRow.portfolio_id == portfolio_id,
                ReconciliationRunRow.trigger_type == "STARTUP"
            )
        ).all()
    assert len(runs) == 1


def test_material_balance_mismatch_activates_durable_kill(
    paper_repository_harness: PaperRepositoryHarness,
) -> None:
    harness = paper_repository_harness
    portfolio_id = UUID(make_portfolio(harness))
    baseline = ReconciliationService(harness.session_factory).reconcile(
        portfolio_id=portfolio_id, trigger="STARTUP", key=f"baseline:{harness.key}"
    )
    with harness.session_factory() as session, session.begin():
        from app.infrastructure.database.mappings.accounting import PortfolioBalanceRow

        balance = session.scalar(
            select(PortfolioBalanceRow).where(PortfolioBalanceRow.portfolio_id == portfolio_id)
        )
        assert balance is not None
        balance.available_amount -= 1
    result = ReconciliationService(harness.session_factory).reconcile(
        portfolio_id=portfolio_id, trigger="STARTUP", key=f"mismatch:{harness.key}"
    )
    assert result.status == "MISMATCH"
    assert "BALANCE_PROJECTION" in {item.code for item in result.findings}
    with harness.session_factory() as session:
        original_row = session.get(ReconciliationRunRow, baseline.run_id)
        mismatch_row = session.get(ReconciliationRunRow, result.run_id)
        assert original_row is not None and mismatch_row is not None
        assert original_row.expected_checksum == mismatch_row.expected_checksum
        assert mismatch_row.expected_checksum != mismatch_row.observed_checksum
        portfolio = session.get(PaperPortfolioRow, portfolio_id)
        assert portfolio is not None
        assert portfolio.kill_switch_active is True
        assert (
            session.scalar(
                select(KillSwitchEventRow).where(KillSwitchEventRow.portfolio_id == portfolio_id)
            )
            is not None
        )
    with harness.session_factory() as restarted_session:
        state = SqlAlchemyKillSwitchRepository(restarted_session).state(
            PortfolioId(portfolio_id), observed_at=NOW
        )
        assert state.status.value.upper() == "ACTIVE"


def test_deterministic_balance_rebuild_preserves_discrepancy(
    paper_repository_harness: PaperRepositoryHarness,
) -> None:
    harness = paper_repository_harness
    portfolio_id = UUID(make_portfolio(harness))
    with harness.session_factory() as session, session.begin():
        from app.infrastructure.database.mappings.accounting import PortfolioBalanceRow

        balance = session.scalar(
            select(PortfolioBalanceRow).where(PortfolioBalanceRow.portfolio_id == portfolio_id)
        )
        assert balance is not None
        balance.available_amount -= 1
    outcome = ReconciliationService(harness.session_factory).reconcile(
        portfolio_id=portfolio_id,
        trigger="STARTUP",
        key=f"repair:{harness.key}",
        allow_projection_repair=True,
    )
    assert outcome.status == "MATCHED"
    assert outcome.repaired is True
    with harness.session_factory() as session:
        from app.infrastructure.database.mappings.operations_audit_reporting import (
            ReconciliationDiscrepancyRow,
        )

        portfolio = session.get(PaperPortfolioRow, portfolio_id)
        assert portfolio is not None
        assert portfolio.kill_switch_active is False
        discrepancy = session.scalar(
            select(ReconciliationDiscrepancyRow).where(
                ReconciliationDiscrepancyRow.status == "RESOLVED"
            )
        )
        assert discrepancy is not None
        assert discrepancy.resolution_audit_event_id is not None


def test_kill_event_remains_authoritative_if_cached_flag_is_cleared(
    paper_repository_harness: PaperRepositoryHarness,
) -> None:
    harness = paper_repository_harness
    portfolio_id = UUID(make_portfolio(harness))
    with harness.session_factory() as session, session.begin():
        portfolio = SqlAlchemyKillSwitchRepository(session).lock_portfolio(portfolio_id)
        SqlAlchemyKillSwitchRepository(session).activate(
            portfolio=portfolio,
            source="SYSTEM",
            reason_code="TEST_HALT",
            reason="test halt",
            actor_type="SYSTEM",
            actor_id="test",
            audit_id=None,
            now=datetime.now(UTC),
            key=f"test-halt:{harness.key}",
        )
    with harness.session_factory() as session, session.begin():
        cached_portfolio = session.get(PaperPortfolioRow, portfolio_id)
        assert cached_portfolio is not None
        cached_portfolio.kill_switch_active = False
    with (
        harness.session_factory() as session,
        session.begin(),
        pytest.raises(KillSwitchStateError, match="already active"),
    ):
        SqlAlchemyKillSwitchRepository(session).activate(
            portfolio=SqlAlchemyKillSwitchRepository(session).lock_portfolio(portfolio_id),
            source="SYSTEM",
            reason_code="DUPLICATE_HALT",
            reason="must not create a second active cycle",
            actor_type="SYSTEM",
            actor_id="test",
            audit_id=None,
            now=datetime.now(UTC),
            key=f"duplicate-halt:{harness.key}",
        )
    with harness.session_factory() as restarted_session:
        state = SqlAlchemyKillSwitchRepository(restarted_session).state(
            PortfolioId(portfolio_id), observed_at=NOW
        )
        assert state.status.value.upper() == "ACTIVE"
    outcome = ReconciliationService(harness.session_factory).reconcile(
        portfolio_id=portfolio_id,
        trigger="STARTUP",
        key=f"cache-check:{harness.key}",
        allow_projection_repair=True,
    )
    assert "KILL_CACHE_MISMATCH" in {finding.code for finding in outcome.findings}
    assert outcome.status == "MATCHED"
    assert outcome.repaired is True
    with harness.session_factory() as session:
        cached_portfolio = session.get(PaperPortfolioRow, portfolio_id)
        assert cached_portfolio is not None
        assert cached_portfolio.kill_switch_active is True
