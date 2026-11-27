"""Indicator, strategy, risk and simulated-execution mappings."""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import Base
from app.infrastructure.database.types import (
    RATE_NUMERIC,
    TIMESTAMPTZ,
    TRADING_NUMERIC,
    UUID_TYPE,
)


def _context_indexes(prefix: str, *identity: str) -> tuple[Index, Index]:
    return (
        Index(
            f"uq_{prefix}_run_identity",
            "backtest_run_id",
            *identity,
            unique=True,
            postgresql_where=text("backtest_run_id IS NOT NULL"),
        ),
        Index(
            f"uq_{prefix}_session_identity",
            "paper_session_id",
            *identity,
            unique=True,
            postgresql_where=text("paper_session_id IS NOT NULL"),
        ),
    )


class IndicatorSnapshotRow(Base):
    """Immutable indicator values for one completed-candle boundary."""

    __tablename__ = "indicator_snapshots"
    __table_args__ = (
        CheckConstraint("num_nonnulls(backtest_run_id, paper_session_id) = 1", name="one_context"),
        CheckConstraint("daily_vwap IS NULL OR daily_vwap >= 0", name="nonnegative_vwap"),
        CheckConstraint("daily_cumulative_volume >= 0", name="nonnegative_cumulative_volume"),
        CheckConstraint("ema_9 IS NULL OR ema_9 >= 0", name="nonnegative_ema9"),
        CheckConstraint("ema_21 IS NULL OR ema_21 >= 0", name="nonnegative_ema21"),
        CheckConstraint(
            "previous_ema_9 IS NULL OR previous_ema_9 >= 0", name="nonnegative_previous_ema9"
        ),
        CheckConstraint(
            "previous_ema_21 IS NULL OR previous_ema_21 >= 0", name="nonnegative_previous_ema21"
        ),
        CheckConstraint(
            "previous_20_volume_average IS NULL OR previous_20_volume_average >= 0",
            name="nonnegative_volume_average",
        ),
        CheckConstraint(
            "volume_threshold IS NULL OR volume_threshold >= 0", name="nonnegative_volume_threshold"
        ),
        CheckConstraint("atr_14 IS NULL OR atr_14 >= 0", name="nonnegative_atr"),
        CheckConstraint(
            "holding_candle_count IS NULL OR holding_candle_count BETWEEN 0 AND 16",
            name="valid_holding_count",
        ),
        CheckConstraint("octet_length(calculation_checksum) = 32", name="checksum_length"),
        *_context_indexes(
            "indicator_snapshots",
            "strategy_definition_id",
            "configuration_snapshot_id",
            "instrument_id",
            "source_candle_id",
        ),
        Index("ix_indicator_snapshots_instrument_candle", "instrument_id", "source_candle_id"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    backtest_run_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("backtest_runs.id", ondelete="RESTRICT")
    )
    paper_session_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("paper_sessions.id", ondelete="RESTRICT")
    )
    configuration_snapshot_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("configuration_snapshots.id", ondelete="RESTRICT"), nullable=False
    )
    strategy_definition_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("strategy_definitions.id", ondelete="RESTRICT"), nullable=False
    )
    instrument_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )
    source_candle_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("candles.id", ondelete="RESTRICT"), nullable=False
    )
    daily_vwap: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    daily_cumulative_volume: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    ema_9: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    ema_21: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    previous_ema_9: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    previous_ema_21: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    previous_20_volume_average: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    volume_threshold: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    atr_14: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    holding_candle_count: Mapped[int | None] = mapped_column(Integer)
    warmup_status: Mapped[str] = mapped_column(Text, nullable=False)
    data_quality_status: Mapped[str] = mapped_column(Text, nullable=False)
    calculation_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class StrategyEvaluationRow(Base):
    """Immutable record of every strategy evaluation, including no-signal results."""

    __tablename__ = "strategy_evaluations"
    __table_args__ = (
        CheckConstraint("num_nonnulls(backtest_run_id, paper_session_id) = 1", name="one_context"),
        CheckConstraint(
            "outcome IN ('ENTRY_PROPOSED','EXIT_PROPOSED','NO_SIGNAL','INPUT_REJECTED')",
            name="valid_outcome",
        ),
        CheckConstraint(
            "data_quality_outcome IN ('VALID','INCOMPLETE','STALE','GAP',"
            "'OUT_OF_ORDER','DUPLICATE','CONFLICT')",
            name="valid_data_quality",
        ),
        CheckConstraint("cardinality(rationale_codes) > 0", name="has_rationale"),
        CheckConstraint(
            "primary_rationale_code = ANY(rationale_codes)", name="primary_in_rationales"
        ),
        CheckConstraint("octet_length(evaluation_checksum) = 32", name="checksum_length"),
        *_context_indexes(
            "strategy_evaluations",
            "strategy_definition_id",
            "configuration_snapshot_id",
            "instrument_id",
            "source_candle_id",
        ),
        Index("ix_strategy_evaluations_outcome_created", "outcome", "created_at"),
        Index("ix_strategy_evaluations_rationale_codes", "rationale_codes", postgresql_using="gin"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    backtest_run_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("backtest_runs.id", ondelete="RESTRICT")
    )
    paper_session_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("paper_sessions.id", ondelete="RESTRICT")
    )
    configuration_snapshot_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("configuration_snapshots.id", ondelete="RESTRICT"), nullable=False
    )
    strategy_definition_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("strategy_definitions.id", ondelete="RESTRICT"), nullable=False
    )
    instrument_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )
    source_candle_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("candles.id", ondelete="RESTRICT"), nullable=False
    )
    indicator_snapshot_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("indicator_snapshots.id", ondelete="RESTRICT")
    )
    signal_candle_close_time: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    primary_rationale_code: Mapped[str] = mapped_column(Text, nullable=False)
    rationale_codes: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    gate_outcomes: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    indicator_values: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    data_quality_outcome: Mapped[str] = mapped_column(Text, nullable=False)
    position_state: Mapped[str] = mapped_column(Text, nullable=False)
    pending_workflow_state: Mapped[str] = mapped_column(Text, nullable=False)
    evaluation_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class TradeIntentRow(Base):
    """Immutable strategy or risk proposal plus a recoverable status projection."""

    __tablename__ = "trade_intents"
    __table_args__ = (
        CheckConstraint("num_nonnulls(backtest_run_id, paper_session_id) = 1", name="one_context"),
        CheckConstraint("origin IN ('STRATEGY','RISK')", name="valid_origin"),
        CheckConstraint("side IN ('BUY','SELL')", name="valid_side"),
        CheckConstraint("intent_type IN ('ENTRY_LONG','EXIT_LONG')", name="valid_type"),
        CheckConstraint(
            "current_status IN ('PROPOSED','APPROVED','REJECTED','SUPERSEDED','EXECUTED')",
            name="valid_status",
        ),
        CheckConstraint("cardinality(rationale_codes) > 0", name="has_rationale"),
        CheckConstraint(
            "origin <> 'STRATEGY' OR strategy_evaluation_id IS NOT NULL",
            name="strategy_has_evaluation",
        ),
        CheckConstraint(
            "(intent_type = 'ENTRY_LONG' AND side = 'BUY' "
            "AND proposed_stop_distance > 0 "
            "AND proposed_maximum_holding_candles = 16) OR "
            "(intent_type = 'EXIT_LONG' AND side = 'SELL' "
            "AND proposed_stop_distance IS NULL "
            "AND proposed_maximum_holding_candles IS NULL)",
            name="intent_shape",
        ),
        CheckConstraint(
            "advisory_quantity IS NULL OR advisory_quantity > 0", name="positive_advisory_quantity"
        ),
        CheckConstraint("octet_length(proposal_checksum) = 32", name="checksum_length"),
        *_context_indexes(
            "trade_intents",
            "strategy_definition_id",
            "instrument_id",
            "signal_candle_id",
            "side",
            "intent_type",
        ),
        Index(
            "uq_trade_intents_active_entry_run",
            "backtest_run_id",
            "instrument_id",
            unique=True,
            postgresql_where=text(
                "backtest_run_id IS NOT NULL AND intent_type = 'ENTRY_LONG' "
                "AND current_status IN ('PROPOSED','APPROVED')"
            ),
        ),
        Index(
            "uq_trade_intents_active_entry_session",
            "paper_session_id",
            "instrument_id",
            unique=True,
            postgresql_where=text(
                "paper_session_id IS NOT NULL AND intent_type = 'ENTRY_LONG' "
                "AND current_status IN ('PROPOSED','APPROVED')"
            ),
        ),
        Index(
            "uq_trade_intents_active_exit_run",
            "backtest_run_id",
            "instrument_id",
            unique=True,
            postgresql_where=text(
                "backtest_run_id IS NOT NULL AND intent_type = 'EXIT_LONG' "
                "AND current_status IN ('PROPOSED','APPROVED')"
            ),
        ),
        Index(
            "uq_trade_intents_active_exit_session",
            "paper_session_id",
            "instrument_id",
            unique=True,
            postgresql_where=text(
                "paper_session_id IS NOT NULL AND intent_type = 'EXIT_LONG' "
                "AND current_status IN ('PROPOSED','APPROVED')"
            ),
        ),
        Index("ix_trade_intents_status_instrument", "current_status", "instrument_id"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    strategy_evaluation_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("strategy_evaluations.id", ondelete="RESTRICT")
    )
    origin: Mapped[str] = mapped_column(Text, nullable=False)
    backtest_run_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("backtest_runs.id", ondelete="RESTRICT")
    )
    paper_session_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("paper_sessions.id", ondelete="RESTRICT")
    )
    configuration_snapshot_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("configuration_snapshots.id", ondelete="RESTRICT"), nullable=False
    )
    strategy_definition_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("strategy_definitions.id", ondelete="RESTRICT"), nullable=False
    )
    instrument_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )
    signal_candle_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("candles.id", ondelete="RESTRICT"), nullable=False
    )
    signal_candle_close_time: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    intent_type: Mapped[str] = mapped_column(Text, nullable=False)
    rationale_codes: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    indicator_values: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    previous_indicator_values: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    signal_ohlcv: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    data_quality_status: Mapped[str] = mapped_column(Text, nullable=False)
    proposed_stop_distance: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    proposed_maximum_holding_candles: Mapped[int | None] = mapped_column(Integer)
    advisory_quantity: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    current_status: Mapped[str] = mapped_column(Text, nullable=False)
    superseded_by_intent_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("trade_intents.id", ondelete="RESTRICT")
    )
    status_updated_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    proposal_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class RiskDecisionRow(Base):
    """Immutable independent risk decision."""

    __tablename__ = "risk_decisions"
    __table_args__ = (
        UniqueConstraint(
            "trade_intent_id",
            "decision_phase",
            "decision_checksum",
            name="uq_risk_decisions_inputs",
        ),
        CheckConstraint(
            "decision_phase IN ('INITIAL','PRE_FILL','MANDATED_EXIT')", name="valid_phase"
        ),
        CheckConstraint(
            "decision IN ('APPROVED','REJECTED','RESIZED','EXIT_REQUIRED')", name="valid_decision"
        ),
        CheckConstraint(
            "((decision IN ('APPROVED','RESIZED')) AND approved_quantity > 0) OR "
            "((decision IN ('REJECTED','EXIT_REQUIRED')) AND approved_quantity IS NULL)",
            name="approved_quantity_shape",
        ),
        CheckConstraint(
            "original_candidate_quantity IS NULL OR original_candidate_quantity > 0",
            name="positive_candidate_quantity",
        ),
        CheckConstraint("consecutive_losing_trades >= 0", name="nonnegative_losing_trades"),
        CheckConstraint("cardinality(reason_codes) > 0", name="has_reasons"),
        CheckConstraint("octet_length(decision_checksum) = 32", name="checksum_length"),
        Index("ix_risk_decisions_portfolio_created", "portfolio_id", "created_at"),
        Index("ix_risk_decisions_intent_phase", "trade_intent_id", "decision_phase"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    trade_intent_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("trade_intents.id", ondelete="RESTRICT"), nullable=False
    )
    configuration_snapshot_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("configuration_snapshots.id", ondelete="RESTRICT"), nullable=False
    )
    portfolio_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("paper_portfolios.id", ondelete="RESTRICT"), nullable=False
    )
    decision_phase: Mapped[str] = mapped_column(Text, nullable=False)
    decision: Mapped[str] = mapped_column(Text, nullable=False)
    approved_quantity: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    original_candidate_quantity: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    reference_price: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    stop_distance: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    portfolio_equity: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    start_of_day_equity: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    daily_realised_pnl: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    current_exposure: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    consecutive_losing_trades: Mapped[int] = mapped_column(Integer, nullable=False)
    reason_codes: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    rule_outcomes: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    instrument_rule_version_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("instrument_rule_versions.id", ondelete="RESTRICT"), nullable=False
    )
    decision_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class OrderRow(Base):
    """Deterministic simulated market order; never an external order."""

    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("client_order_id", name="uq_orders_client_order_id"),
        UniqueConstraint("trade_intent_id", name="uq_orders_trade_intent"),
        CheckConstraint("order_type = 'MARKET'", name="market_only"),
        CheckConstraint("simulation_mode IN ('BACKTEST','PAPER')", name="valid_mode"),
        CheckConstraint("side IN ('BUY','SELL')", name="valid_side"),
        CheckConstraint("requested_quantity > 0", name="positive_requested_quantity"),
        CheckConstraint(
            "final_quantity IS NULL OR final_quantity > 0", name="positive_final_quantity"
        ),
        CheckConstraint(
            "status IN ('PENDING','DUE','FILLED','REJECTED','FAILED','CANCELLED')",
            name="valid_status",
        ),
        CheckConstraint("execution_timing = 'NEXT_OPEN'", name="next_open_only"),
        CheckConstraint(
            "fee_rate >= 0 AND spread_rate >= 0 AND slippage_rate >= 0",
            name="nonnegative_cost_rates",
        ),
        CheckConstraint(
            "status <> 'FILLED' OR (final_quantity IS NOT NULL "
            "AND final_risk_decision_id IS NOT NULL)",
            name="filled_shape",
        ),
        CheckConstraint("status <> 'FAILED' OR failure_code IS NOT NULL", name="failed_has_code"),
        Index(
            "ix_orders_due",
            "status",
            "due_open_time",
            postgresql_where=text("status IN ('PENDING','DUE')"),
        ),
        Index("ix_orders_portfolio_instrument_status", "portfolio_id", "instrument_id", "status"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    client_order_id: Mapped[str] = mapped_column(Text, nullable=False)
    trade_intent_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("trade_intents.id", ondelete="RESTRICT"), nullable=False
    )
    initial_risk_decision_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("risk_decisions.id", ondelete="RESTRICT"), nullable=False
    )
    final_risk_decision_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("risk_decisions.id", ondelete="RESTRICT")
    )
    configuration_snapshot_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("configuration_snapshots.id", ondelete="RESTRICT"), nullable=False
    )
    portfolio_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("paper_portfolios.id", ondelete="RESTRICT"), nullable=False
    )
    instrument_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )
    order_type: Mapped[str] = mapped_column(Text, nullable=False)
    simulation_mode: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    requested_quantity: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    final_quantity: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    due_open_time: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    fee_rate: Mapped[Decimal] = mapped_column(RATE_NUMERIC, nullable=False)
    spread_rate: Mapped[Decimal] = mapped_column(RATE_NUMERIC, nullable=False)
    slippage_rate: Mapped[Decimal] = mapped_column(RATE_NUMERIC, nullable=False)
    execution_timing: Mapped[str] = mapped_column(Text, nullable=False)
    failure_code: Mapped[str | None] = mapped_column(Text)
    failure_summary: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    status_updated_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class ExecutableOpenObservationRow(Base):
    """Persisted open-only execution boundary without future candle fields."""

    __tablename__ = "executable_open_observations"
    __table_args__ = (
        UniqueConstraint("event_identity", name="uq_executable_open_observations_event_identity"),
        CheckConstraint("num_nonnulls(backtest_run_id, paper_session_id) = 1", name="one_context"),
        CheckConstraint("source = 'BINANCE'", name="source_binance"),
        CheckConstraint("interval_code = '15m'", name="interval_15m"),
        CheckConstraint("executable_reference_open_price >= 0", name="nonnegative_price"),
        CheckConstraint("octet_length(observation_checksum) = 32", name="checksum_length"),
        *_context_indexes(
            "executable_open_observations", "instrument_id", "interval_code", "opening_timestamp"
        ),
        Index(
            "ix_executable_open_observations_source_open",
            "source",
            "source_identity",
            "opening_timestamp",
        ),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    event_identity: Mapped[str] = mapped_column(Text, nullable=False)
    backtest_run_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("backtest_runs.id", ondelete="RESTRICT")
    )
    paper_session_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("paper_sessions.id", ondelete="RESTRICT")
    )
    instrument_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )
    interval_code: Mapped[str] = mapped_column(Text, nullable=False)
    opening_timestamp: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    executable_reference_open_price: Mapped[Decimal] = mapped_column(
        TRADING_NUMERIC, nullable=False
    )
    source: Mapped[str] = mapped_column(Text, nullable=False)
    source_identity: Mapped[str] = mapped_column(Text, nullable=False)
    observation_timestamp: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    historical_candle_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("candles.id", ondelete="RESTRICT")
    )
    source_observation_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("candle_source_observations.id", ondelete="RESTRICT")
    )
    observation_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class ProcessingEventGuardRow(Base):
    """Independent idempotency guard for CLOSE and OPEN event phases."""

    __tablename__ = "processing_event_guards"
    __table_args__ = (
        UniqueConstraint("event_identity", name="uq_processing_event_guards_event_identity"),
        CheckConstraint("num_nonnulls(backtest_run_id, paper_session_id) = 1", name="one_context"),
        CheckConstraint("event_phase IN ('CLOSE','OPEN')", name="valid_phase"),
        CheckConstraint("interval_code = '15m'", name="interval_15m"),
        CheckConstraint("status IN ('PROCESSING','COMPLETED','FAILED')", name="valid_status"),
        CheckConstraint("octet_length(payload_checksum) = 32", name="checksum_length"),
        CheckConstraint(
            "(event_phase = 'CLOSE' AND completed_candle_id IS NOT NULL "
            "AND executable_open_observation_id IS NULL) OR "
            "(event_phase = 'OPEN' AND completed_candle_id IS NULL "
            "AND executable_open_observation_id IS NOT NULL)",
            name="phase_reference_shape",
        ),
        CheckConstraint(
            "status <> 'COMPLETED' OR completed_at IS NOT NULL", name="completed_has_time"
        ),
        *_context_indexes(
            "processing_event_guards",
            "instrument_id",
            "interval_code",
            "event_phase",
            "boundary_open_time",
        ),
        Index("ix_processing_event_guards_status_created", "status", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    event_identity: Mapped[str] = mapped_column(Text, nullable=False)
    backtest_run_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("backtest_runs.id", ondelete="RESTRICT")
    )
    paper_session_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("paper_sessions.id", ondelete="RESTRICT")
    )
    instrument_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )
    interval_code: Mapped[str] = mapped_column(Text, nullable=False)
    event_phase: Mapped[str] = mapped_column(Text, nullable=False)
    boundary_open_time: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    completed_candle_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("candles.id", ondelete="RESTRICT")
    )
    executable_open_observation_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("executable_open_observations.id", ondelete="RESTRICT")
    )
    payload_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)


class FillRow(Base):
    """Single immutable complete simulated fill for a successful order."""

    __tablename__ = "fills"
    __table_args__ = (
        UniqueConstraint("order_id", name="uq_fills_order"),
        CheckConstraint("side IN ('BUY','SELL')", name="valid_side"),
        CheckConstraint(
            "quantity > 0 AND fill_price > 0 AND notional > 0 AND reference_open_price >= 0",
            name="positive_values",
        ),
        CheckConstraint(
            "spread_amount >= 0 AND slippage_amount >= 0 AND fee_amount >= 0",
            name="nonnegative_costs",
        ),
        CheckConstraint("fee_asset = 'USDT'", name="fee_asset_usdt"),
        CheckConstraint("octet_length(fill_checksum) = 32", name="checksum_length"),
        Index("ix_fills_portfolio_time", "portfolio_id", "fill_time"),
        Index("ix_fills_instrument_time", "instrument_id", "fill_time"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    order_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("orders.id", ondelete="RESTRICT"), nullable=False
    )
    portfolio_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("paper_portfolios.id", ondelete="RESTRICT"), nullable=False
    )
    instrument_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )
    executable_open_observation_id: Mapped[UUID] = mapped_column(
        UUID_TYPE,
        ForeignKey("executable_open_observations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    fill_time: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    quantity: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    fill_price: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    notional: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    reference_open_price: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    spread_amount: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    slippage_amount: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    fee_amount: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    fee_asset: Mapped[str] = mapped_column(Text, nullable=False)
    execution_model_version: Mapped[str] = mapped_column(Text, nullable=False)
    fill_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
