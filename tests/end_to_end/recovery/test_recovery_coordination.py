"""Persisted Phase 16 reconciliation across the three trading crash windows."""

from uuid import uuid4

import pytest
from sqlalchemy import text

from app.application.models.management import AuthenticatedActor, ManagementRole
from app.backtesting.orchestrator import BacktestOrchestrator
from app.domain.models.state import BacktestRunStatus
from app.execution.simulator import SimulatedExecutionSimulator
from app.infrastructure.services.kill_switch import KillSwitchService
from app.infrastructure.services.management import ManagementRequestContext
from app.infrastructure.services.reconciliation import ReconciliationService
from tests.fixtures.backtesting.builders import BacktestDatabaseHarness


@pytest.mark.parametrize("window", ["after_close", "before_fill", "after_fill"])
def test_crash_window_recovery_reconciles_without_duplicate_effects(
    backtest_harness: BacktestDatabaseHarness,
    monkeypatch: pytest.MonkeyPatch,
    window: str,
) -> None:
    interrupted = False

    def after_close(_boundary: object) -> None:
        nonlocal interrupted
        if window == "after_close" and not interrupted:
            interrupted = True
            raise RuntimeError("injected crash")

    def after_fill(_application: object) -> None:
        nonlocal interrupted
        if window == "after_fill" and not interrupted:
            interrupted = True
            raise RuntimeError("injected crash")

    original = SimulatedExecutionSimulator.execute_due_order

    def before_fill(self: object, *args: object, **kwargs: object) -> object:
        nonlocal interrupted
        if window == "before_fill" and not interrupted:
            interrupted = True
            raise RuntimeError("injected crash")
        return original(self, *args, **kwargs)  # type: ignore[arg-type]

    if window == "before_fill":
        monkeypatch.setattr(SimulatedExecutionSimulator, "execute_due_order", before_fill)
    with pytest.raises(RuntimeError, match="injected crash"):
        BacktestOrchestrator(
            session_factory=backtest_harness.session_factory,
            after_close_hook=after_close,
            after_fill_hook=after_fill,
        ).run(backtest_harness.run_id)
    result = BacktestOrchestrator(session_factory=backtest_harness.session_factory).run(
        backtest_harness.run_id
    )
    assert result.status is BacktestRunStatus.COMPLETED
    connection = backtest_harness.connection
    assert connection.execute(text("SELECT count(*) FROM reconciliation_runs")).scalar_one() >= 1
    assert connection.execute(text("SELECT count(*) FROM fills")).scalar_one() == 3
    assert connection.execute(text("SELECT count(DISTINCT order_id) FROM fills")).scalar_one() == 3
    assert (
        connection.execute(text("SELECT count(*) FROM reconciliation_discrepancies")).scalar_one()
        == 0
    )


def test_projection_mismatch_after_restart_is_rebuilt_with_evidence(
    backtest_harness: BacktestDatabaseHarness,
) -> None:
    interrupted = False

    def after_close(_boundary: object) -> None:
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise RuntimeError("injected crash")

    with pytest.raises(RuntimeError, match="injected crash"):
        BacktestOrchestrator(
            session_factory=backtest_harness.session_factory,
            after_close_hook=after_close,
        ).run(backtest_harness.run_id)
    backtest_harness.connection.execute(
        text(
            "UPDATE portfolio_balances SET available_amount = available_amount - 1 "
            "WHERE asset_code = 'USDT'"
        )
    )
    result = BacktestOrchestrator(session_factory=backtest_harness.session_factory).run(
        backtest_harness.run_id
    )
    assert result.status is BacktestRunStatus.COMPLETED
    assert (
        backtest_harness.connection.execute(
            text("SELECT count(*) FROM reconciliation_discrepancies WHERE status = 'RESOLVED'")
        ).scalar_one()
        >= 1
    )
    assert (
        backtest_harness.connection.execute(
            text("SELECT count(*) FROM kill_switch_events")
        ).scalar_one()
        == 0
    )


def test_pending_entry_is_cancelled_on_durable_halt(
    backtest_harness: BacktestDatabaseHarness,
) -> None:
    def after_close(_boundary: object) -> None:
        pending = backtest_harness.connection.execute(
            text("SELECT count(*) FROM orders WHERE side = 'BUY' AND status IN ('PENDING','DUE')")
        ).scalar_one()
        if pending:
            raise RuntimeError("pending entry restored")

    with pytest.raises(RuntimeError, match="pending entry restored"):
        BacktestOrchestrator(
            session_factory=backtest_harness.session_factory,
            after_close_hook=after_close,
        ).run(backtest_harness.run_id)
    portfolio_id = backtest_harness.connection.execute(
        text("SELECT portfolio_id FROM backtest_runs WHERE id = :run_id"),
        {"run_id": backtest_harness.run_id.value},
    ).scalar_one()
    context = ManagementRequestContext(
        actor=AuthenticatedActor("operator", ManagementRole.OPERATOR),
        request_id=uuid4(),
        correlation_id=uuid4(),
        idempotency_key="pending-halt",
    )
    KillSwitchService(backtest_harness.session_factory).activate(
        portfolio_id, "MANUAL_HALT", "stop pending entries", "checksum", context
    )
    assert (
        backtest_harness.connection.execute(
            text("SELECT count(*) FROM orders WHERE side = 'BUY' AND status IN ('PENDING','DUE')")
        ).scalar_one()
        == 0
    )
    assert (
        backtest_harness.connection.execute(
            text("SELECT count(*) FROM orders WHERE side = 'BUY' AND status = 'CANCELLED'")
        ).scalar_one()
        >= 1
    )
    assert (
        backtest_harness.connection.execute(
            text("SELECT kill_switch_active FROM paper_portfolios WHERE id = :id"),
            {"id": portfolio_id},
        ).scalar_one()
        is True
    )


def test_active_kill_allows_valid_exit_and_blocks_later_entries(
    backtest_harness: BacktestDatabaseHarness,
) -> None:
    connection = backtest_harness.connection
    portfolio_id = connection.execute(
        text("SELECT portfolio_id FROM backtest_runs WHERE id = :run_id"),
        {"run_id": backtest_harness.run_id.value},
    ).scalar_one()
    activated = False

    def halt_after_first_entry(_boundary: object) -> None:
        nonlocal activated
        if activated or not connection.execute(
            text("SELECT EXISTS (SELECT 1 FROM fills WHERE side = 'BUY')")
        ).scalar_one():
            return
        context = ManagementRequestContext(
            actor=AuthenticatedActor("operator", ManagementRole.OPERATOR),
            request_id=uuid4(),
            correlation_id=uuid4(),
            idempotency_key="halt-after-entry",
        )
        KillSwitchService(backtest_harness.session_factory).activate(
            portfolio_id, "MANUAL_HALT", "halt new entries", "checksum", context
        )
        activated = True

    result = BacktestOrchestrator(session_factory=backtest_harness.session_factory).run(
        backtest_harness.run_id, safe_boundary_hook=halt_after_first_entry
    )
    assert activated
    assert result.status is BacktestRunStatus.COMPLETED
    fills = connection.execute(
        text("SELECT side, count(*) FROM fills GROUP BY side ORDER BY side")
    ).all()
    assert [tuple(row) for row in fills] == [("BUY", 1), ("SELL", 1)]
    assert connection.execute(
        text("SELECT kill_switch_active FROM paper_portfolios WHERE id = :id"),
        {"id": portfolio_id},
    ).scalar_one() is True


def test_position_projection_rebuild_from_fills(
    backtest_harness: BacktestDatabaseHarness,
) -> None:
    result = BacktestOrchestrator(session_factory=backtest_harness.session_factory).run(
        backtest_harness.run_id
    )
    assert result.status is BacktestRunStatus.COMPLETED
    connection = backtest_harness.connection
    portfolio_id = connection.execute(
        text("SELECT portfolio_id FROM backtest_runs WHERE id = :run_id"),
        {"run_id": backtest_harness.run_id.value},
    ).scalar_one()
    position_id = connection.execute(
        text("SELECT id FROM positions WHERE status = 'OPEN' LIMIT 1")
    ).scalar_one()
    connection.execute(
        text("UPDATE positions SET quantity = quantity - 1 WHERE id = :id"),
        {"id": position_id},
    )
    outcome = ReconciliationService(backtest_harness.session_factory).reconcile(
        portfolio_id=portfolio_id,
        trigger="MANUAL",
        key=f"position-rebuild:{portfolio_id}",
        allow_projection_repair=True,
    )
    assert outcome.status == "MATCHED", [
        (finding.code, finding.repairable) for finding in outcome.findings
    ]
    assert outcome.repaired is True
    assert any(finding.code == "POSITION_PROJECTION" for finding in outcome.findings)
    assert (
        connection.execute(
            text("SELECT count(*) FROM reconciliation_discrepancies WHERE status = 'RESOLVED'")
        ).scalar_one()
        >= 1
    )
    assert (
        connection.execute(
            text("SELECT count(*) FROM kill_switch_events WHERE portfolio_id = :id"),
            {"id": portfolio_id},
        ).scalar_one()
        == 0
    )


def test_duplicate_backtest_job_recovery_is_idempotent(
    backtest_harness: BacktestDatabaseHarness,
) -> None:
    orchestrator = BacktestOrchestrator(session_factory=backtest_harness.session_factory)
    first = orchestrator.run(backtest_harness.run_id)
    counts = backtest_harness.connection.execute(
        text(
            "SELECT (SELECT count(*) FROM strategy_evaluations), "
            "(SELECT count(*) FROM orders), (SELECT count(*) FROM fills), "
            "(SELECT count(*) FROM balance_ledger_entries), "
            "(SELECT count(*) FROM reconciliation_runs)"
        )
    ).one()
    second = orchestrator.run(backtest_harness.run_id)
    replay_counts = backtest_harness.connection.execute(
        text(
            "SELECT (SELECT count(*) FROM strategy_evaluations), "
            "(SELECT count(*) FROM orders), (SELECT count(*) FROM fills), "
            "(SELECT count(*) FROM balance_ledger_entries), "
            "(SELECT count(*) FROM reconciliation_runs)"
        )
    ).one()
    assert first.status is second.status is BacktestRunStatus.COMPLETED
    assert first.result_checksum == second.result_checksum
    assert counts == replay_counts
