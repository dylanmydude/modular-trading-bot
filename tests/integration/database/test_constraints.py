"""Representative PostgreSQL constraint and trigger tests."""

from uuid import UUID

import pytest
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.integration.database.conftest import (
    CANDLE_ID,
    CONFIGURATION_ID,
    DATASET_ID,
    INSTRUMENT_ID,
    RUN_ID,
    insert_backtest_context,
    insert_candle,
    insert_configuration,
    insert_instrument_rule,
)


def test_configuration_snapshot_is_immutable(db_connection: Connection) -> None:
    insert_configuration(db_connection)
    with pytest.raises(DBAPIError, match="immutable and append-only"):
        db_connection.execute(
            text("UPDATE configuration_snapshots SET schema_version = 2 WHERE id = :id"),
            {"id": CONFIGURATION_ID},
        )


def test_conflicting_canonical_candle_cannot_overwrite_identity(
    db_connection: Connection,
) -> None:
    insert_candle(db_connection)
    with pytest.raises(IntegrityError):
        db_connection.execute(
            text(
                """
                INSERT INTO candles
                    (id, source, instrument_id, source_symbol, source_identifier,
                     interval_code, open_time, close_time, open, high, low, close, volume,
                     is_closed, validation_status, ingested_at, canonical_checksum,
                     raw_payload_checksum)
                VALUES
                    (:id, 'BINANCE', :instrument_id, 'BTCUSDT', 'conflicting-source-id',
                     '15m', '2024-01-01 00:00:00+00', '2024-01-01 00:15:00+00',
                     100, 103, 99, 102, 10, true, 'VALID',
                     '2024-01-01 00:17:00+00', decode(repeat('66', 32), 'hex'),
                     decode(repeat('77', 32), 'hex'))
                """
            ),
            {
                "id": UUID("50000000-0000-4000-8000-000000000002"),
                "instrument_id": INSTRUMENT_ID,
            },
        )


def test_sealed_dataset_membership_cannot_change(db_connection: Connection) -> None:
    insert_backtest_context(db_connection, dataset_status="BUILDING")
    insert_candle(db_connection)
    membership_id = UUID("70000000-0000-4000-8000-000000000001")
    db_connection.execute(
        text(
            """
            INSERT INTO historical_dataset_candles
                (id, historical_dataset_id, candle_id, instrument_id, ordinal, added_at)
            VALUES (:id, :dataset_id, :candle_id, :instrument_id, 0,
                    '2024-01-01 00:20:00+00')
            """
        ),
        {
            "id": membership_id,
            "dataset_id": DATASET_ID,
            "candle_id": CANDLE_ID,
            "instrument_id": INSTRUMENT_ID,
        },
    )
    db_connection.execute(
        text(
            """
            UPDATE historical_datasets
               SET status = 'SEALED', dataset_checksum = decode(repeat('22', 32), 'hex'),
                   candle_count = 1, sealed_at = '2024-01-02 00:00:00+00'
             WHERE id = :id
            """
        ),
        {"id": DATASET_ID},
    )
    with pytest.raises(DBAPIError, match="sealed historical dataset membership"):
        db_connection.execute(
            text("DELETE FROM historical_dataset_candles WHERE id = :id"),
            {"id": membership_id},
        )


def test_context_xor_rejects_missing_context(db_connection: Connection) -> None:
    with pytest.raises(IntegrityError):
        db_connection.execute(
            text(
                """
                INSERT INTO candle_source_observations
                    (id, source, source_symbol, interval_code, outcome, raw_payload,
                     raw_payload_checksum, validation_errors, observed_at)
                VALUES
                    (:id, 'BINANCE', 'BTCUSDT', '15m', 'INVALID', '{}'::jsonb,
                     decode(repeat('88', 32), 'hex'), ARRAY['MALFORMED'],
                     '2024-01-01 00:00:00+00')
                """
            ),
            {"id": UUID("80000000-0000-4000-8000-000000000001")},
        )


def _insert_evaluation(connection: Connection, evaluation_id: UUID) -> None:
    connection.execute(
        text(
            """
            INSERT INTO strategy_evaluations
                (id, backtest_run_id, configuration_snapshot_id, strategy_definition_id,
                 instrument_id, source_candle_id, signal_candle_close_time, outcome,
                 primary_rationale_code, rationale_codes, gate_outcomes, indicator_values,
                 data_quality_outcome, position_state, pending_workflow_state,
                 evaluation_checksum, created_at)
            VALUES
                (:id, :run_id, :configuration_id,
                 '00000000-0000-5000-8000-000000000100', :instrument_id, :candle_id,
                 '2024-01-01 00:15:00+00', 'NO_SIGNAL', 'NO_SIGNAL_VOLUME',
                 ARRAY['NO_SIGNAL_VOLUME'], '{}'::jsonb, '{}'::jsonb, 'VALID',
                 'READY', 'NONE', decode(repeat('99', 32), 'hex'),
                 '2024-01-01 00:15:01+00')
            """
        ),
        {
            "id": evaluation_id,
            "run_id": RUN_ID,
            "configuration_id": CONFIGURATION_ID,
            "instrument_id": INSTRUMENT_ID,
            "candle_id": CANDLE_ID,
        },
    )


def test_strategy_evaluation_identity_is_unique(db_connection: Connection) -> None:
    insert_backtest_context(db_connection)
    insert_candle(db_connection)
    _insert_evaluation(db_connection, UUID("90000000-0000-4000-8000-000000000001"))
    with pytest.raises(IntegrityError):
        _insert_evaluation(db_connection, UUID("90000000-0000-4000-8000-000000000002"))


def _insert_open_observation(connection: Connection) -> UUID:
    observation_id = UUID("a0000000-0000-4000-8000-000000000001")
    connection.execute(
        text(
            """
            INSERT INTO executable_open_observations
                (id, event_identity, backtest_run_id, instrument_id, interval_code,
                 opening_timestamp, executable_reference_open_price, source,
                 source_identity, observation_timestamp, historical_candle_id,
                 observation_checksum, created_at)
            VALUES
                (:id, 'test:open:2024-01-01T00:00:00Z', :run_id, :instrument_id, '15m',
                 '2024-01-01 00:00:00+00', 100, 'BINANCE',
                 'BTCUSDT:15m:1704067200', '2024-01-01 00:00:00+00', :candle_id,
                 decode(repeat('aa', 32), 'hex'), '2024-01-01 00:00:00+00')
            """
        ),
        {
            "id": observation_id,
            "run_id": RUN_ID,
            "instrument_id": INSTRUMENT_ID,
            "candle_id": CANDLE_ID,
        },
    )
    return observation_id


def test_close_and_open_guards_are_distinct_at_same_timestamp(
    db_connection: Connection,
) -> None:
    insert_backtest_context(db_connection)
    insert_candle(db_connection)
    open_observation_id = _insert_open_observation(db_connection)
    db_connection.execute(
        text(
            """
            INSERT INTO processing_event_guards
                (id, event_identity, backtest_run_id, instrument_id, interval_code,
                 event_phase, boundary_open_time, completed_candle_id,
                 executable_open_observation_id, payload_checksum, status,
                 created_at, completed_at)
            VALUES
                (:close_id, 'test:close', :run_id, :instrument_id, '15m', 'CLOSE',
                 '2024-01-01 00:00:00+00', :candle_id, NULL,
                 decode(repeat('bb', 32), 'hex'), 'COMPLETED',
                 '2024-01-01 00:15:00+00', '2024-01-01 00:15:00+00'),
                (:open_id, 'test:open', :run_id, :instrument_id, '15m', 'OPEN',
                 '2024-01-01 00:00:00+00', NULL, :observation_id,
                 decode(repeat('cc', 32), 'hex'), 'COMPLETED',
                 '2024-01-01 00:00:00+00', '2024-01-01 00:00:01+00')
            """
        ),
        {
            "close_id": UUID("b0000000-0000-4000-8000-000000000001"),
            "open_id": UUID("b0000000-0000-4000-8000-000000000002"),
            "run_id": RUN_ID,
            "instrument_id": INSTRUMENT_ID,
            "candle_id": CANDLE_ID,
            "observation_id": open_observation_id,
        },
    )
    assert (
        db_connection.scalar(
            text("SELECT count(*) FROM processing_event_guards WHERE backtest_run_id = :run_id"),
            {"run_id": RUN_ID},
        )
        == 2
    )
    with pytest.raises(IntegrityError):
        db_connection.execute(
            text(
                """
                INSERT INTO processing_event_guards
                    (id, event_identity, backtest_run_id, instrument_id, interval_code,
                     event_phase, boundary_open_time, completed_candle_id,
                     payload_checksum, status, created_at)
                VALUES
                    ('b0000000-0000-4000-8000-000000000003', 'test:close:duplicate',
                     :run_id, :instrument_id, '15m', 'CLOSE',
                     '2024-01-01 00:00:00+00', :candle_id,
                     decode(repeat('dd', 32), 'hex'), 'PROCESSING',
                     '2024-01-01 00:15:00+00')
                """
            ),
            {"run_id": RUN_ID, "instrument_id": INSTRUMENT_ID, "candle_id": CANDLE_ID},
        )


def test_append_only_ledger_rejects_update(db_connection: Connection) -> None:
    insert_backtest_context(db_connection)
    audit_id = UUID("c0000000-0000-4000-8000-000000000001")
    ledger_id = UUID("d0000000-0000-4000-8000-000000000001")
    db_connection.execute(
        text(
            """
            INSERT INTO audit_events
                (id, event_type, actor_type, actor_id, request_id, correlation_id,
                 idempotency_key, target_type, target_id, outcome, occurred_at)
            VALUES
                (:id, 'PORTFOLIO_DEPOSIT', 'SERVICE', 'integration-test',
                 'c1000000-0000-4000-8000-000000000001',
                 'c2000000-0000-4000-8000-000000000001',
                 'test-deposit', 'PAPER_PORTFOLIO', :portfolio_id, 'SUCCEEDED',
                 '2024-01-01 00:00:00+00')
            """
        ),
        {"id": audit_id, "portfolio_id": "20000000-0000-4000-8000-000000000001"},
    )
    db_connection.execute(
        text(
            """
            INSERT INTO balance_ledger_entries
                (id, portfolio_id, ledger_group_id, asset_code, bucket, entry_type,
                 amount, audit_event_id, idempotency_key, effective_at, created_at,
                 description)
            VALUES
                (:id, :portfolio_id, 'd1000000-0000-4000-8000-000000000001',
                 'USDT', 'AVAILABLE', 'DEPOSIT', 1000, :audit_id, 'test:deposit:usdt',
                 '2024-01-01 00:00:00+00', '2024-01-01 00:00:00+00', 'Test deposit')
            """
        ),
        {
            "id": ledger_id,
            "portfolio_id": "20000000-0000-4000-8000-000000000001",
            "audit_id": audit_id,
        },
    )
    with pytest.raises(DBAPIError, match="immutable and append-only"):
        db_connection.execute(
            text("UPDATE balance_ledger_entries SET amount = 2000 WHERE id = :id"),
            {"id": ledger_id},
        )


def test_kill_switch_reset_requires_ordered_request(db_connection: Connection) -> None:
    insert_backtest_context(db_connection)
    activation_id = UUID("e0000000-0000-4000-8000-000000000001")
    cycle_id = UUID("e1000000-0000-4000-8000-000000000001")
    db_connection.execute(
        text(
            """
            INSERT INTO kill_switch_events
                (id, portfolio_id, activation_cycle_id, event_type, source,
                 reason_code, reason, actor_type, actor_id, safety_check_results,
                 occurred_at, created_at)
            VALUES
                (:id, :portfolio_id, :cycle_id, 'ACTIVATED', 'SYSTEM',
                 'TEST_ACTIVATION', 'Test activation', 'SERVICE', 'integration-test',
                 '{}'::jsonb, '2024-01-01 00:00:00+00', '2024-01-01 00:00:00+00')
            """
        ),
        {
            "id": activation_id,
            "portfolio_id": "20000000-0000-4000-8000-000000000001",
            "cycle_id": cycle_id,
        },
    )
    with pytest.raises(DBAPIError, match="reset result must reference reset request"):
        db_connection.execute(
            text(
                """
                INSERT INTO kill_switch_events
                    (id, portfolio_id, activation_cycle_id, event_type, source,
                     reason_code, reason, actor_type, actor_id, safety_check_results,
                     related_event_id, occurred_at, created_at)
                VALUES
                    ('e2000000-0000-4000-8000-000000000001', :portfolio_id,
                     :cycle_id, 'RESET_APPROVED', 'SYSTEM', 'TEST_RESET', 'Invalid reset',
                     'SERVICE', 'integration-test', '{}'::jsonb, :activation_id,
                     '2024-01-01 00:01:00+00', '2024-01-01 00:01:00+00')
                """
            ),
            {
                "portfolio_id": "20000000-0000-4000-8000-000000000001",
                "cycle_id": cycle_id,
                "activation_id": activation_id,
            },
        )


def _insert_approved_intent_and_order(
    connection: Connection, *, order_status: str = "REJECTED"
) -> UUID:
    evaluation_id = UUID("91000000-0000-4000-8000-000000000001")
    intent_id = UUID("92000000-0000-4000-8000-000000000001")
    risk_id = UUID("93000000-0000-4000-8000-000000000001")
    order_id = UUID("94000000-0000-4000-8000-000000000001")
    _insert_evaluation(connection, evaluation_id)
    insert_instrument_rule(connection)
    connection.execute(
        text(
            """
            INSERT INTO trade_intents
                (id, strategy_evaluation_id, origin, backtest_run_id,
                 configuration_snapshot_id, strategy_definition_id, instrument_id,
                 signal_candle_id, signal_candle_close_time, side, intent_type,
                 rationale_codes, indicator_values, previous_indicator_values,
                 signal_ohlcv, data_quality_status, proposed_stop_distance,
                 proposed_maximum_holding_candles, current_status, status_updated_at,
                 created_at, proposal_checksum)
            VALUES
                (:id, :evaluation_id, 'STRATEGY', :run_id, :configuration_id,
                 '00000000-0000-5000-8000-000000000100', :instrument_id, :candle_id,
                 '2024-01-01 00:15:00+00', 'BUY', 'ENTRY_LONG',
                 ARRAY['ENTRY_VWAP_MOMENTUM_CONFIRMED'], '{}'::jsonb, '{}'::jsonb,
                 '{}'::jsonb, 'VALID', 3, 16, 'APPROVED',
                 '2024-01-01 00:15:01+00', '2024-01-01 00:15:01+00',
                 decode(repeat('ab', 32), 'hex'))
            """
        ),
        {
            "id": intent_id,
            "evaluation_id": evaluation_id,
            "run_id": RUN_ID,
            "configuration_id": CONFIGURATION_ID,
            "instrument_id": INSTRUMENT_ID,
            "candle_id": CANDLE_ID,
        },
    )
    connection.execute(
        text(
            """
            INSERT INTO risk_decisions
                (id, trade_intent_id, configuration_snapshot_id, portfolio_id,
                 decision_phase, decision, approved_quantity,
                 original_candidate_quantity, reference_price, stop_distance,
                 portfolio_equity, start_of_day_equity, daily_realised_pnl,
                 current_exposure, consecutive_losing_trades, reason_codes,
                 rule_outcomes, instrument_rule_version_id, decision_checksum, created_at)
            VALUES
                (:id, :intent_id, :configuration_id, :portfolio_id, 'INITIAL',
                 'APPROVED', 0.1, 0.1, 100, 3, 10000, 10000, 0, 0, 0,
                 ARRAY['RISK_APPROVED'], '{}'::jsonb, :rule_id,
                 decode(repeat('ac', 32), 'hex'), '2024-01-01 00:15:02+00')
            """
        ),
        {
            "id": risk_id,
            "intent_id": intent_id,
            "configuration_id": CONFIGURATION_ID,
            "portfolio_id": "20000000-0000-4000-8000-000000000001",
            "rule_id": "60000000-0000-4000-8000-000000000001",
        },
    )
    connection.execute(
        text(
            """
            INSERT INTO orders
                (id, client_order_id, trade_intent_id, initial_risk_decision_id,
                 configuration_snapshot_id, portfolio_id, instrument_id, order_type,
                 simulation_mode, side, requested_quantity, due_open_time, status,
                 fee_rate, spread_rate, slippage_rate, execution_timing,
                 created_at, status_updated_at)
            VALUES
                (:id, 'test-order-1', :intent_id, :risk_id, :configuration_id,
                 :portfolio_id, :instrument_id, 'MARKET', 'BACKTEST', 'BUY', 0.1,
                 '2024-01-01 00:00:00+00', :status, 0.001, 0.0002, 0.0001,
                 'NEXT_OPEN', '2024-01-01 00:15:03+00', '2024-01-01 00:15:03+00')
            """
        ),
        {
            "id": order_id,
            "intent_id": intent_id,
            "risk_id": risk_id,
            "configuration_id": CONFIGURATION_ID,
            "portfolio_id": "20000000-0000-4000-8000-000000000001",
            "instrument_id": INSTRUMENT_ID,
            "status": order_status,
        },
    )
    return order_id


def test_one_order_per_approved_intent(db_connection: Connection) -> None:
    insert_backtest_context(db_connection)
    insert_candle(db_connection)
    _insert_approved_intent_and_order(db_connection)
    with pytest.raises(IntegrityError):
        db_connection.execute(
            text(
                """
                INSERT INTO orders
                    (id, client_order_id, trade_intent_id, initial_risk_decision_id,
                     configuration_snapshot_id, portfolio_id, instrument_id, order_type,
                     simulation_mode, side, requested_quantity, due_open_time, status,
                     fee_rate, spread_rate, slippage_rate, execution_timing,
                     created_at, status_updated_at)
                SELECT
                    '94000000-0000-4000-8000-000000000002', 'test-order-2',
                    trade_intent_id, initial_risk_decision_id,
                    configuration_snapshot_id, portfolio_id, instrument_id, order_type,
                    simulation_mode, side, requested_quantity, due_open_time, status,
                    fee_rate, spread_rate, slippage_rate, execution_timing,
                    created_at, status_updated_at
                  FROM orders WHERE client_order_id = 'test-order-1'
                """
            )
        )


def test_rejected_order_cannot_have_a_fill(db_connection: Connection) -> None:
    insert_backtest_context(db_connection)
    insert_candle(db_connection)
    order_id = _insert_approved_intent_and_order(db_connection)
    observation_id = _insert_open_observation(db_connection)
    db_connection.execute(
        text(
            """
            INSERT INTO fills
                (id, order_id, portfolio_id, instrument_id,
                 executable_open_observation_id, fill_time, side, quantity, fill_price,
                 notional, reference_open_price, spread_amount, slippage_amount,
                 fee_amount, fee_asset, execution_model_version, fill_checksum, created_at)
            VALUES
                ('95000000-0000-4000-8000-000000000001', :order_id, :portfolio_id,
                 :instrument_id, :observation_id, '2024-01-01 00:00:00+00', 'BUY',
                 0.1, 100, 10, 100, 0, 0, 0.01, 'USDT', '1.0.0',
                 decode(repeat('ad', 32), 'hex'), '2024-01-01 00:00:01+00')
            """
        ),
        {
            "order_id": order_id,
            "portfolio_id": "20000000-0000-4000-8000-000000000001",
            "instrument_id": INSTRUMENT_ID,
            "observation_id": observation_id,
        },
    )
    with pytest.raises(DBAPIError, match="non-FILLED order cannot have a fill"):
        db_connection.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


def test_position_quantity_check_and_single_fill_constraint_are_present(
    db_connection: Connection,
) -> None:
    constraint_definitions = db_connection.scalars(
        text(
            """
            SELECT pg_get_constraintdef(oid)
              FROM pg_constraint
             WHERE conname IN ('ck_positions_valid_quantities', 'uq_fills_order')
            """
        )
    ).all()
    assert any("quantity >=" in definition for definition in constraint_definitions)
    assert any(definition == "UNIQUE (order_id)" for definition in constraint_definitions)
