"""Full shared-service deterministic backtest acceptance tests."""

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

import pytest
from sqlalchemy import text

from app.backtesting.event_loop import EventLoopStep
from app.backtesting.orchestrator import BacktestOrchestrator
from app.config.models import StrategyConfiguration
from app.domain.models.state import BacktestRunStatus
from app.domain.value_objects.identifiers import PortfolioId
from app.infrastructure.repositories.portfolio.positions import SqlAlchemyPositionRepository
from app.risk.state import RiskState
from tests.fixtures.backtesting.builders import (
    INTERVAL,
    START,
    BacktestDatabaseHarness,
)


def test_sealed_two_instrument_run_uses_authoritative_ordering(
    backtest_harness: BacktestDatabaseHarness,
) -> None:
    result = BacktestOrchestrator(
        session_factory=backtest_harness.session_factory
    ).run(backtest_harness.run_id)

    assert result.status is BacktestRunStatus.COMPLETED
    assert len(result.result_checksum) == 32
    records = result.trace
    first_boundary = START + timedelta(minutes=15)
    first = tuple(record for record in records if record.boundary_timestamp == first_boundary)
    assert tuple(record.step for record in first[:9]) == (
        EventLoopStep.CANDLE_CLOSED,
        EventLoopStep.COMPLETED_CANDLE_EMITTED,
        EventLoopStep.CONTINUITY_VALIDATED,
        EventLoopStep.INDICATORS_UPDATED,
        EventLoopStep.HOLDING_CANDLE_COUNTED,
        EventLoopStep.RISK_EXITS_EVALUATED,
        EventLoopStep.ORDINARY_EXITS_EVALUATED,
        EventLoopStep.ENTRIES_EVALUATED,
        EventLoopStep.CLOSE_FACTS_PERSISTED,
    )
    assert first[0].subject == "BTC/USDT"
    assert first[9].subject == "ETH/USDT"
    assert tuple(record.step for record in first[18:]) == (
        EventLoopStep.NEXT_OPEN_REACHED,
        EventLoopStep.EXECUTABLE_OPEN_EMITTED,
        EventLoopStep.EXECUTABLE_OPEN_EMITTED,
        EventLoopStep.DUE_EXITS_EXECUTED,
        EventLoopStep.DUE_ENTRY_RISK_RECHECKED,
        EventLoopStep.DUE_ENTRIES_EXECUTED,
        EventLoopStep.FILLS_ACCOUNTING_PERSISTED,
        EventLoopStep.BOUNDARY_CONSISTENCY_VERIFIED,
        EventLoopStep.OPEN_CHECKPOINT_COMMITTED,
        EventLoopStep.FUTURE_FIELDS_HIDDEN,
    )
    assert first[-2].step is EventLoopStep.OPEN_CHECKPOINT_COMMITTED
    assert first[-1].step is EventLoopStep.FUTURE_FIELDS_HIDDEN

    first_order_at = backtest_harness.connection.execute(
        text("SELECT min(created_at) FROM orders")
    ).scalar_one()
    assert first_order_at == START + 21 * INTERVAL

    executable_entries = backtest_harness.connection.execute(
        text(
            """
            SELECT o.initial_risk_decision_id, o.final_risk_decision_id,
                   o.requested_quantity, o.final_quantity,
                   rd.decision_phase, rd.reference_price,
                   eo.executable_reference_open_price,
                   ti.signal_candle_id, eo.historical_candle_id
            FROM orders o
            JOIN trade_intents ti ON ti.id = o.trade_intent_id
            JOIN fills f ON f.order_id = o.id
            JOIN risk_decisions rd ON rd.id = o.final_risk_decision_id
            JOIN executable_open_observations eo
              ON eo.id = f.executable_open_observation_id
            WHERE o.side = 'BUY'
            ORDER BY o.due_open_time, o.id
            """
        )
    ).all()
    assert len(executable_entries) == 2
    for entry in executable_entries:
        assert entry.initial_risk_decision_id != entry.final_risk_decision_id
        assert entry.decision_phase == "PRE_FILL"
        assert entry.reference_price == entry.executable_reference_open_price
        assert entry.final_quantity <= entry.requested_quantity
        assert entry.signal_candle_id != entry.historical_candle_id


def test_exit_fill_precedes_same_boundary_entry_and_holding_reaches_16(
    backtest_harness: BacktestDatabaseHarness,
) -> None:
    BacktestOrchestrator(session_factory=backtest_harness.session_factory).run(
        backtest_harness.run_id
    )

    fills = backtest_harness.connection.execute(
        text(
            """
            SELECT f.id, f.side, i.canonical_symbol, f.fill_time,
                   f.executable_open_observation_id
            FROM fills f JOIN instruments i ON i.id = f.instrument_id
            ORDER BY i.canonical_symbol, f.fill_time
            """
        )
    ).all()
    assert [(row.side, row.canonical_symbol) for row in fills] == [
        ("BUY", "BTC/USDT"),
        ("SELL", "BTC/USDT"),
        ("BUY", "ETH/USDT"),
    ]
    assert fills[1].fill_time == fills[2].fill_time
    movement_order = {
        row.fill_id: row.first_sequence
        for row in backtest_harness.connection.execute(
            text(
                """
                SELECT fill_id, min(ledger_sequence) AS first_sequence
                FROM balance_ledger_entries
                WHERE fill_id IS NOT NULL
                GROUP BY fill_id
                """
            )
        )
    }
    assert movement_order[fills[1].id] < movement_order[fills[2].id]
    positions = backtest_harness.connection.execute(
        text(
            """
            SELECT i.canonical_symbol, p.status, p.holding_candle_count
            FROM positions p JOIN instruments i ON i.id = p.instrument_id
            ORDER BY i.canonical_symbol
            """
        )
    ).all()
    assert positions[0] == ("BTC/USDT", "CLOSED", 16)
    assert positions[1] == ("ETH/USDT", "OPEN", 1)
    holding_boundaries = tuple(
        backtest_harness.connection.execute(
            text(
                """
                SELECT (ae.payload->>'completed_holding_candles')::integer
                FROM application_events ae
                JOIN positions p ON p.id = ae.aggregate_id
                JOIN instruments i ON i.id = p.instrument_id
                WHERE ae.event_type = 'POSITION_HOLDING_CANDLE_COUNTED'
                  AND i.canonical_symbol = 'BTC/USDT'
                  AND (ae.payload->>'completed_holding_candles')::integer
                      IN (1, 15, 16)
                ORDER BY ae.aggregate_version
                """
            )
        ).scalars()
    )
    assert holding_boundaries == (1, 15, 16)


def test_repeated_run_has_same_checksum_and_no_duplicate_facts(
    backtest_harness: BacktestDatabaseHarness,
) -> None:
    orchestrator = BacktestOrchestrator(
        session_factory=backtest_harness.session_factory
    )
    first = orchestrator.run(backtest_harness.run_id)
    counts_before = _counts(backtest_harness)

    replay = BacktestOrchestrator(
        session_factory=backtest_harness.session_factory
    ).run(backtest_harness.run_id)

    assert replay.result_checksum == first.result_checksum
    assert replay.trace == ()
    assert _counts(backtest_harness) == counts_before


@pytest.mark.parametrize(
    ("prior_daily_pnl", "prior_losses", "expected_reason"),
    [
        (Decimal("-199.9"), 0, "RISK_REJECT_DAILY_LOSS_HALT"),
        (Decimal(0), 2, "RISK_REJECT_CONSECUTIVE_LOSS_HALT"),
    ],
)
def test_exit_loss_halt_rejects_same_boundary_entry(
    backtest_harness: BacktestDatabaseHarness,
    monkeypatch: pytest.MonkeyPatch,
    prior_daily_pnl: Decimal,
    prior_losses: int,
    expected_reason: str,
) -> None:
    run = backtest_harness.run_service.get(backtest_harness.run_id)
    state = RiskState(
        portfolio_id=PortfolioId(run.portfolio_id.value),
        risk_utc_date=START.date(),
        start_of_day_equity=Decimal("10000"),
        daily_realised_profit_and_loss=prior_daily_pnl,
        consecutive_losing_completed_trades=prior_losses,
        as_of=START,
    )
    monkeypatch.setattr(
        BacktestOrchestrator,
        "_recover_risk_state",
        lambda self, **kwargs: state,
    )
    BacktestOrchestrator(session_factory=backtest_harness.session_factory).run(
        backtest_harness.run_id
    )
    rows = backtest_harness.connection.execute(
        text(
            """
            SELECT o.status, o.side, i.canonical_symbol, rd.reason_codes
            FROM orders o
            JOIN instruments i ON i.id = o.instrument_id
            JOIN risk_decisions rd ON rd.id = o.final_risk_decision_id
            WHERE i.canonical_symbol = 'ETH/USDT' AND o.side = 'BUY'
            """
        )
    ).all()
    assert len(rows) == 1
    assert rows[0].status == "REJECTED"
    assert expected_reason in rows[0].reason_codes
    assert backtest_harness.connection.execute(
        text("""SELECT count(*) FROM fills f JOIN instruments i ON i.id = f.instrument_id
                WHERE i.canonical_symbol = 'ETH/USDT'"""),
    ).scalar_one() == 0


@pytest.mark.parametrize(
    "backtest_harness",
    [StrategyConfiguration(reward_to_risk_multiple=Decimal("3.25"))],
    indirect=True,
)
def test_non_default_reward_to_risk_reconstructs_exact_target(
    backtest_harness: BacktestDatabaseHarness,
) -> None:
    harness = backtest_harness
    BacktestOrchestrator(session_factory=harness.session_factory).run(harness.run_id)
    run = harness.run_service.get(harness.run_id)
    with harness.session_factory() as session:
        positions = SqlAlchemyPositionRepository(session).list(PortfolioId(run.portfolio_id.value))
        rebuilt = SqlAlchemyPositionRepository(session).reconstruct_from_fills(
            PortfolioId(run.portfolio_id.value)
        )
    assert len(positions) == len(rebuilt) > 0
    for position, reconstructed in zip(positions, rebuilt, strict=True):
        assert position.position_id == reconstructed.position_id
        assert position.quantity == reconstructed.quantity
        assert position.fixed_stop_price == reconstructed.fixed_stop_price
        assert position.fixed_target_price == reconstructed.fixed_target_price
        assert position.realised_profit_and_loss == reconstructed.realised_profit_and_loss
        distance = position.average_entry_price - position.fixed_stop_price
        expected_target = (
            position.average_entry_price + Decimal("3.25") * distance
        ).quantize(Decimal("0.000000000000000001"), rounding=ROUND_HALF_UP)
        assert position.fixed_target_price == expected_target


def test_risk_mandated_exit_is_persisted_before_ordinary_exit_path(
    backtest_harness: BacktestDatabaseHarness,
) -> None:
    result = BacktestOrchestrator(
        session_factory=backtest_harness.session_factory,
        risk_exit_policy=lambda context, _portfolio: context.open_position is not None,
    ).run(backtest_harness.run_id)

    mandated = backtest_harness.connection.execute(
        text(
            """
            SELECT ti.origin, ti.strategy_evaluation_id, ti.signal_candle_close_time,
                   rd.decision_phase, rd.decision, o.side, f.side AS fill_side
            FROM trade_intents ti
            JOIN risk_decisions rd ON rd.trade_intent_id = ti.id
            JOIN orders o ON o.trade_intent_id = ti.id
            JOIN fills f ON f.order_id = o.id
            WHERE ti.origin = 'RISK' AND rd.decision_phase = 'MANDATED_EXIT'
            ORDER BY ti.signal_candle_close_time
            """
        )
    ).all()
    assert mandated
    assert all(row.strategy_evaluation_id is None for row in mandated)
    assert all(row.decision == "EXIT_REQUIRED" for row in mandated)
    assert all((row.side, row.fill_side) == ("SELL", "SELL") for row in mandated)
    first_mandate_at = mandated[0].signal_candle_close_time
    assert backtest_harness.connection.execute(
        text(
            """
            SELECT count(*) FROM strategy_evaluations
            WHERE signal_candle_close_time = :boundary
            """
        ),
        {"boundary": first_mandate_at},
    ).scalar_one() == 2
    steps = tuple(
        record.step
        for record in result.trace
        if record.boundary_timestamp == first_mandate_at
        and record.subject == "BTC/USDT"
    )
    assert steps.index(EventLoopStep.RISK_EXITS_EVALUATED) < steps.index(
        EventLoopStep.ORDINARY_EXITS_EVALUATED
    )


def _counts(harness: BacktestDatabaseHarness) -> tuple[int, ...]:
    return tuple(
        harness.connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
        for table in (
            "strategy_evaluations",
            "trade_intents",
            "risk_decisions",
            "orders",
            "fills",
            "balance_ledger_entries",
            "processing_event_guards",
        )
    )
