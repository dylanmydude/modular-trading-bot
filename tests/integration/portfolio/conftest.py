"""Transactional fill/accounting PostgreSQL fixtures."""

import os
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.configuration import ExecutionAssumptions
from app.domain.models.intents import ApprovedTradeIntent, TradeSide
from app.domain.models.market_data import BTC_USDT, InstrumentRules
from app.domain.value_objects.identifiers import (
    AuditEventId,
    ConfigurationId,
    CorrelationId,
    InstrumentRuleVersionId,
    IntentId,
    PortfolioId,
    RiskDecisionId,
)
from app.domain.value_objects.time import CandleInterval
from app.execution.simulator import SimulatedExecutionSimulator
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.portfolio.unit_of_work import (
    OpeningDepositAuthority,
    SqlAlchemyPortfolioUnitOfWorkFactory,
)
from tests.integration.database.conftest import (
    CANDLE_ID,
    CONFIGURATION_ID,
    INSTRUMENT_ID,
    RULE_ID,
    RUN_ID,
    insert_backtest_context,
    insert_candle,
    insert_instrument_rule,
)
from tests.integration.database.conftest import (
    PORTFOLIO_ID as DATABASE_PORTFOLIO_ID,
)

BUY_SIGNAL_CLOSE = datetime(2024, 1, 1, 0, 15, tzinfo=UTC)
SELL_SIGNAL_CLOSE = datetime(2024, 1, 1, 0, 30, tzinfo=UTC)
SELL_CANDLE_ID = UUID("50000000-0000-4000-8000-000000000002")
SECOND_BUY_CANDLE_ID = UUID("50000000-0000-4000-8000-000000000003")


@dataclass(frozen=True, slots=True)
class ExecutionCase:
    """One persisted pending order and its deterministic complete-fill result."""

    order: object
    fill: object
    observation_id: UUID


@dataclass(frozen=True, slots=True)
class PortfolioHarness:
    """Outer rollback transaction with savepoint-based portfolio units."""

    connection: Connection
    session_factory: SessionFactory
    unit_of_work_factory: SqlAlchemyPortfolioUnitOfWorkFactory

    @property
    def portfolio_id(self) -> PortfolioId:
        return PortfolioId(DATABASE_PORTFOLIO_ID)

    def deposit(self, amount: Decimal = Decimal("1000")) -> None:
        with self.unit_of_work_factory() as unit_of_work:
            unit_of_work.record_opening_deposit(opening_deposit_authority(amount))

    def prepare_buy(self) -> ExecutionCase:
        return prepare_execution_case(
            self.connection,
            side=TradeSide.BUY,
            index=1,
            signal_close=BUY_SIGNAL_CLOSE,
            signal_candle_id=CANDLE_ID,
            reference_price=Decimal("100"),
        )

    def prepare_sell(self) -> ExecutionCase:
        insert_test_candle(
            self.connection,
            candle_id=SELL_CANDLE_ID,
            open_timestamp=BUY_SIGNAL_CLOSE,
            open_price=Decimal("105"),
        )
        return prepare_execution_case(
            self.connection,
            side=TradeSide.SELL,
            index=2,
            signal_close=SELL_SIGNAL_CLOSE,
            signal_candle_id=SELL_CANDLE_ID,
            reference_price=Decimal("110"),
        )

    def prepare_second_buy(self) -> ExecutionCase:
        insert_test_candle(
            self.connection,
            candle_id=SECOND_BUY_CANDLE_ID,
            open_timestamp=BUY_SIGNAL_CLOSE,
            open_price=Decimal("105"),
        )
        return prepare_execution_case(
            self.connection,
            side=TradeSide.BUY,
            index=3,
            signal_close=SELL_SIGNAL_CLOSE,
            signal_candle_id=SECOND_BUY_CANDLE_ID,
            reference_price=Decimal("105"),
        )


@pytest.fixture
def portfolio_harness() -> Iterator[PortfolioHarness]:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    with engine.connect() as connection:
        outer = connection.begin()
        connection.execute(text("SET LOCAL TIME ZONE 'UTC'"))
        insert_backtest_context(connection)
        insert_candle(connection)
        insert_instrument_rule(connection)
        factory: SessionFactory = sessionmaker(
            bind=connection,
            class_=Session,
            autoflush=False,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        harness = PortfolioHarness(
            connection=connection,
            session_factory=factory,
            unit_of_work_factory=SqlAlchemyPortfolioUnitOfWorkFactory(factory),
        )
        try:
            yield harness
        finally:
            if outer.is_active:
                outer.rollback()
    engine.dispose()


def opening_deposit_authority(amount: Decimal = Decimal("1000")) -> OpeningDepositAuthority:
    return OpeningDepositAuthority(
        audit_event_id=AuditEventId.from_string("a1000000-0000-4000-8000-000000000001"),
        portfolio_id=PortfolioId(DATABASE_PORTFOLIO_ID),
        amount=amount,
        actor_type="TEST",
        actor_id="phase-10",
        request_id=UUID("a2000000-0000-4000-8000-000000000001"),
        correlation_id=CorrelationId.from_string(
            "a3000000-0000-4000-8000-000000000001"
        ),
        idempotency_key="phase-10-opening-deposit",
        occurred_at=datetime(2024, 1, 1, tzinfo=UTC),
    )


def prepare_execution_case(
    connection: Connection,
    *,
    side: TradeSide,
    index: int,
    signal_close: datetime,
    signal_candle_id: UUID,
    reference_price: Decimal,
) -> ExecutionCase:
    intent_id = UUID(f"92000000-0000-4000-8000-{index:012d}")
    risk_id = UUID(f"93000000-0000-4000-8000-{index:012d}")
    evaluation_id = UUID(f"91000000-0000-4000-8000-{index:012d}")
    observation_id = UUID(f"a0000000-0000-4000-8000-{index:012d}")
    _insert_evaluation(
        connection,
        evaluation_id=evaluation_id,
        candle_id=signal_candle_id,
        signal_close=signal_close,
        side=side,
    )
    _insert_intent_and_risk(
        connection,
        intent_id=intent_id,
        risk_id=risk_id,
        evaluation_id=evaluation_id,
        candle_id=signal_candle_id,
        signal_close=signal_close,
        side=side,
    )
    approved = ApprovedTradeIntent(
        proposed_intent_id=IntentId(intent_id),
        instrument=BTC_USDT,
        side=side,
        approved_quantity=Decimal("1"),
        configuration_id=ConfigurationId(CONFIGURATION_ID),
        approved_at=signal_close,
    )
    simulator = SimulatedExecutionSimulator()
    pending = simulator.schedule_order(
        approved,
        initial_risk_decision_id=RiskDecisionId(risk_id),
        portfolio_id=PortfolioId(DATABASE_PORTFOLIO_ID),
        signal_close_timestamp=signal_close,
    )
    _insert_order(connection, pending)
    event = ExecutableOpenEvent(
        instrument=BTC_USDT,
        interval=CandleInterval.FIFTEEN_MINUTES,
        opening_timestamp=signal_close,
        executable_reference_open_price=reference_price,
        source_identity=f"BTCUSDT:15m:{signal_close.isoformat()}",
        observation_timestamp=signal_close,
    )
    _insert_open_observation(connection, observation_id=observation_id, event=event)
    rules = InstrumentRules(
        version_id=InstrumentRuleVersionId(RULE_ID),
        instrument=BTC_USDT,
        minimum_quantity=Decimal("0.00001"),
        quantity_step=Decimal("0.00001"),
        price_tick=Decimal("0.01"),
        minimum_notional=Decimal("5"),
        effective_from=datetime(2024, 1, 1, tzinfo=UTC),
        observed_at=datetime(2024, 1, 1, tzinfo=UTC),
    )
    result = simulator.execute_due_order(pending, event, ExecutionAssumptions(), rules)
    assert result.fill is not None
    return ExecutionCase(
        order=result.order,
        fill=result.fill,
        observation_id=observation_id,
    )


def _insert_evaluation(
    connection: Connection,
    *,
    evaluation_id: UUID,
    candle_id: UUID,
    signal_close: datetime,
    side: TradeSide,
) -> None:
    outcome = "ENTRY_PROPOSED" if side is TradeSide.BUY else "EXIT_PROPOSED"
    rationale = (
        "ENTRY_VWAP_MOMENTUM_CONFIRMED"
        if side is TradeSide.BUY
        else "EXIT_CLOSE_BELOW_VWAP"
    )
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
                 :signal_close, :outcome, :rationale, ARRAY[:rationale], '{}'::jsonb,
                 '{}'::jsonb, 'VALID', 'READY', 'NONE', :checksum, :signal_close)
            """
        ),
        {
            "id": evaluation_id,
            "run_id": RUN_ID,
            "configuration_id": CONFIGURATION_ID,
            "instrument_id": INSTRUMENT_ID,
            "candle_id": candle_id,
            "signal_close": signal_close,
            "outcome": outcome,
            "rationale": rationale,
            "checksum": bytes([evaluation_id.int % 251]) * 32,
        },
    )


def _insert_intent_and_risk(
    connection: Connection,
    *,
    intent_id: UUID,
    risk_id: UUID,
    evaluation_id: UUID,
    candle_id: UUID,
    signal_close: datetime,
    side: TradeSide,
) -> None:
    is_buy = side is TradeSide.BUY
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
                 :signal_close, :side, :intent_type, ARRAY[:rationale], '{}'::jsonb,
                 '{}'::jsonb, '{}'::jsonb, 'VALID', :stop_distance, :holding,
                 'APPROVED', :signal_close, :signal_close, :checksum)
            """
        ),
        {
            "id": intent_id,
            "evaluation_id": evaluation_id,
            "run_id": RUN_ID,
            "configuration_id": CONFIGURATION_ID,
            "instrument_id": INSTRUMENT_ID,
            "candle_id": candle_id,
            "signal_close": signal_close,
            "side": side.value.upper(),
            "intent_type": "ENTRY_LONG" if is_buy else "EXIT_LONG",
            "rationale": (
                "ENTRY_VWAP_MOMENTUM_CONFIRMED" if is_buy else "EXIT_CLOSE_BELOW_VWAP"
            ),
            "stop_distance": Decimal("3") if is_buy else None,
            "holding": 16 if is_buy else None,
            "checksum": bytes([intent_id.int % 251]) * 32,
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
                 'APPROVED', 1, 1, 100, 3, 1000, 1000, 0, 0, 0,
                 ARRAY['RISK_APPROVED'], '{}'::jsonb, :rule_id, :checksum, :created_at)
            """
        ),
        {
            "id": risk_id,
            "intent_id": intent_id,
            "configuration_id": CONFIGURATION_ID,
            "portfolio_id": DATABASE_PORTFOLIO_ID,
            "rule_id": RULE_ID,
            "checksum": bytes([risk_id.int % 251]) * 32,
            "created_at": signal_close,
        },
    )


def _insert_order(connection: Connection, order: object) -> None:
    from app.domain.models.orders import SimulatedOrder

    if not isinstance(order, SimulatedOrder):
        raise TypeError("simulated order required")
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
                (:id, :client_order_id, :intent_id, :risk_id, :configuration_id,
                 :portfolio_id, :instrument_id, 'MARKET', 'BACKTEST', :side, :quantity,
                 :due_open, 'PENDING', :fee_rate, :spread_rate, :slippage_rate,
                 'NEXT_OPEN', :created_at, :created_at)
            """
        ),
        {
            "id": order.order_id.value,
            "client_order_id": order.client_order_id,
            "intent_id": order.approved_intent_id.value,
            "risk_id": order.initial_risk_decision_id.value,
            "configuration_id": order.configuration_id.value,
            "portfolio_id": order.portfolio_id.value,
            "instrument_id": INSTRUMENT_ID,
            "side": order.side.value.upper(),
            "quantity": order.requested_quantity,
            "due_open": order.due_opening_timestamp,
            "fee_rate": order.fee_rate,
            "spread_rate": order.spread_rate,
            "slippage_rate": order.slippage_rate,
            "created_at": order.created_at,
        },
    )


def _insert_open_observation(
    connection: Connection,
    *,
    observation_id: UUID,
    event: ExecutableOpenEvent,
) -> None:
    connection.execute(
        text(
            """
            INSERT INTO executable_open_observations
                (id, event_identity, backtest_run_id, instrument_id, interval_code,
                 opening_timestamp, executable_reference_open_price, source,
                 source_identity, observation_timestamp, observation_checksum, created_at)
            VALUES
                (:id, :event_identity, :run_id, :instrument_id, '15m', :opening,
                 :price, 'BINANCE', :source_identity, :observed, :checksum, :observed)
            """
        ),
        {
            "id": observation_id,
            "event_identity": f"test:{event.source_identity}",
            "run_id": RUN_ID,
            "instrument_id": INSTRUMENT_ID,
            "opening": event.opening_timestamp,
            "price": event.executable_reference_open_price,
            "source_identity": event.source_identity,
            "observed": event.observation_timestamp,
            "checksum": bytes([observation_id.int % 251]) * 32,
        },
    )


def insert_test_candle(
    connection: Connection,
    *,
    candle_id: UUID,
    open_timestamp: datetime,
    open_price: Decimal,
) -> None:
    connection.execute(
        text(
            """
            INSERT INTO candles
                (id, source, instrument_id, source_symbol, source_identifier,
                 interval_code, open_time, close_time, open, high, low, close, volume,
                 source_trade_count, is_closed, validation_status, ingested_at,
                 canonical_checksum, raw_payload_checksum)
            VALUES
                (:id, 'BINANCE', :instrument_id, 'BTCUSDT', :source_identity,
                 '15m', :open_time, :close_time, :open, :high, :low, :close, 10,
                 20, true, 'VALID', :close_time, :canonical_checksum, :raw_checksum)
            """
        ),
        {
            "id": candle_id,
            "instrument_id": INSTRUMENT_ID,
            "source_identity": f"BTCUSDT:15m:{open_timestamp.isoformat()}",
            "open_time": open_timestamp,
            "close_time": open_timestamp + timedelta(minutes=15),
            "open": open_price,
            "high": open_price + Decimal("2"),
            "low": open_price - Decimal("2"),
            "close": open_price + Decimal("1"),
            "canonical_checksum": bytes([candle_id.int % 251]) * 32,
            "raw_checksum": bytes([(candle_id.int + 1) % 251]) * 32,
        },
    )
