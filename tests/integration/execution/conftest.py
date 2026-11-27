"""Transactional approved-order persistence fixtures."""

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import Connection, text
from sqlalchemy.orm import Session

from app.domain.models.intents import ApprovedTradeIntent, TradeSide
from app.domain.models.market_data import BTC_USDT
from app.domain.value_objects.identifiers import (
    ConfigurationId,
    IntentId,
    PortfolioId,
    RiskDecisionId,
)
from tests.integration.database.conftest import (
    CANDLE_ID,
    CONFIGURATION_ID,
    INSTRUMENT_ID,
    RULE_ID,
    RUN_ID,
    db_connection,
    insert_backtest_context,
    insert_candle,
    insert_instrument_rule,
)
from tests.integration.database.conftest import (
    PORTFOLIO_ID as DATABASE_PORTFOLIO_ID,
)

__all__ = ["db_connection"]

INTENT_UUID = UUID("92000000-0000-4000-8000-000000000001")
RISK_UUID = UUID("93000000-0000-4000-8000-000000000001")
SIGNAL_CLOSE = datetime(2024, 1, 1, 0, 15, tzinfo=UTC)


def insert_approved_intent_graph(connection: Connection) -> None:
    """Insert the minimum existing Phase 8 graph required by an order."""
    insert_backtest_context(connection)
    insert_candle(connection)
    insert_instrument_rule(connection)
    evaluation_id = UUID("91000000-0000-4000-8000-000000000001")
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
                 '2024-01-01 00:15:00+00', 'ENTRY_PROPOSED',
                 'ENTRY_VWAP_MOMENTUM_CONFIRMED',
                 ARRAY['ENTRY_VWAP_MOMENTUM_CONFIRMED'], '{}'::jsonb, '{}'::jsonb,
                 'VALID', 'READY', 'NONE', decode(repeat('91', 32), 'hex'),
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
                 '2024-01-01 00:15:00+00', '2024-01-01 00:15:00+00',
                 decode(repeat('92', 32), 'hex'))
            """
        ),
        {
            "id": INTENT_UUID,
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
                 'APPROVED', 1.23456, 1.23456, 100, 3, 10000, 10000, 0, 0, 0,
                 ARRAY['RISK_APPROVED'], '{}'::jsonb, :rule_id,
                 decode(repeat('93', 32), 'hex'), '2024-01-01 00:15:00+00')
            """
        ),
        {
            "id": RISK_UUID,
            "intent_id": INTENT_UUID,
            "configuration_id": CONFIGURATION_ID,
            "portfolio_id": DATABASE_PORTFOLIO_ID,
            "rule_id": RULE_ID,
        },
    )


def approved_intent() -> ApprovedTradeIntent:
    """Return the domain form of the persisted approval."""
    return ApprovedTradeIntent(
        proposed_intent_id=IntentId(INTENT_UUID),
        instrument=BTC_USDT,
        side=TradeSide.BUY,
        approved_quantity=Decimal("1.23456"),
        configuration_id=ConfigurationId(CONFIGURATION_ID),
        approved_at=SIGNAL_CLOSE,
    )


@pytest.fixture
def db_session(db_connection: Connection) -> Iterator[Session]:
    """Provide an ORM session joined to the outer rollback transaction."""
    session = Session(bind=db_connection, autoflush=False, expire_on_commit=False)
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def seeded_order_context(db_connection: Connection) -> None:
    insert_approved_intent_graph(db_connection)


def portfolio_id() -> PortfolioId:
    return PortfolioId(DATABASE_PORTFOLIO_ID)


def risk_id() -> RiskDecisionId:
    return RiskDecisionId(RISK_UUID)
