"""Committed-phase restart and fill/checkpoint crash-window tests."""

import pytest
from sqlalchemy import text

from app.backtesting.orchestrator import BacktestOrchestrator
from app.backtesting.recovery import BoundaryConsistencyError
from app.domain.models.state import BacktestRunStatus
from app.execution.simulator import SimulatedExecutionSimulator
from tests.fixtures.backtesting.builders import BacktestDatabaseHarness


def test_close_committed_open_pending_resumes_without_duplicate_decision(
    backtest_harness: BacktestDatabaseHarness,
) -> None:
    interrupted = False

    def stop_after_close(_boundary):  # type: ignore[no-untyped-def]
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise RuntimeError("close committed")

    with pytest.raises(RuntimeError, match="close committed"):
        BacktestOrchestrator(
            session_factory=backtest_harness.session_factory,
            after_close_hook=stop_after_close,
        ).run(backtest_harness.run_id)
    evaluations_after_close = backtest_harness.connection.execute(
        text("SELECT count(*) FROM strategy_evaluations")
    ).scalar_one()

    result = BacktestOrchestrator(
        session_factory=backtest_harness.session_factory
    ).run(backtest_harness.run_id)

    assert result.status is BacktestRunStatus.COMPLETED
    assert evaluations_after_close == 2
    assert backtest_harness.connection.execute(
        text(
            """
            SELECT count(*) FROM strategy_evaluations
            WHERE signal_candle_close_time = '2024-01-01 00:15:00+00'
            """
        )
    ).scalar_one() == 2


def test_fill_committed_before_checkpoint_recovers_without_second_fill(
    backtest_harness: BacktestDatabaseHarness,
) -> None:
    interrupted = False

    def stop_after_fill(_application):  # type: ignore[no-untyped-def]
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise RuntimeError("fill committed")

    with pytest.raises(RuntimeError, match="fill committed"):
        BacktestOrchestrator(
            session_factory=backtest_harness.session_factory,
            after_fill_hook=stop_after_fill,
        ).run(backtest_harness.run_id)
    assert backtest_harness.connection.execute(
        text("SELECT count(*) FROM fills")
    ).scalar_one() == 1

    result = BacktestOrchestrator(
        session_factory=backtest_harness.session_factory
    ).run(backtest_harness.run_id)

    assert result.status is BacktestRunStatus.COMPLETED
    assert backtest_harness.connection.execute(
        text("SELECT count(*) FROM fills")
    ).scalar_one() == 3
    assert backtest_harness.connection.execute(
        text(
            """
            SELECT count(*) FROM orders
            WHERE status IN ('PENDING', 'DUE') AND due_open_time <=
                (SELECT requested_end FROM historical_datasets
                 WHERE id = :dataset_id)
            """
        ),
        {"dataset_id": backtest_harness.dataset_id.value},
    ).scalar_one() == 0


def test_open_interruption_before_fill_commit_does_not_skip_due_order(
    backtest_harness: BacktestDatabaseHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = SimulatedExecutionSimulator.execute_due_order
    interrupted = False

    def interrupt_first_execution(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise RuntimeError("before fill commit")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(
        SimulatedExecutionSimulator,
        "execute_due_order",
        interrupt_first_execution,
    )
    with pytest.raises(RuntimeError, match="before fill commit"):
        BacktestOrchestrator(
            session_factory=backtest_harness.session_factory
        ).run(backtest_harness.run_id)
    assert backtest_harness.connection.execute(
        text("SELECT count(*) FROM fills")
    ).scalar_one() == 0
    assert backtest_harness.connection.execute(
        text("SELECT count(*) FROM orders WHERE status IN ('PENDING', 'DUE')")
    ).scalar_one() == 1

    result = BacktestOrchestrator(
        session_factory=backtest_harness.session_factory
    ).run(backtest_harness.run_id)

    assert result.status is BacktestRunStatus.COMPLETED
    assert backtest_harness.connection.execute(
        text("SELECT count(*) FROM fills")
    ).scalar_one() == 3


def test_inconsistent_projection_does_not_commit_open_checkpoint(
    backtest_harness: BacktestDatabaseHarness,
) -> None:
    backtest_harness.connection.execute(
        text(
            """
            UPDATE portfolio_balances
            SET available_amount = available_amount - 1
            WHERE portfolio_id = (
                SELECT portfolio_id FROM backtest_runs WHERE id = :run_id
            ) AND asset_code = 'USDT'
            """
        ),
        {"run_id": backtest_harness.run_id.value},
    )

    with pytest.raises(BoundaryConsistencyError):
        BacktestOrchestrator(
            session_factory=backtest_harness.session_factory
        ).run(backtest_harness.run_id)

    open_guards = backtest_harness.connection.execute(
        text(
            """
            SELECT status FROM processing_event_guards
            WHERE event_phase = 'OPEN'
            ORDER BY instrument_id
            """
        )
    ).scalars()
    assert tuple(open_guards) == ("PROCESSING", "PROCESSING")
    phases = backtest_harness.connection.execute(
        text("SELECT current_phase FROM processing_checkpoints ORDER BY instrument_id")
    ).scalars()
    assert tuple(phases) == ("OPEN", "OPEN")
