"""Trade-intent and independent risk-decision contracts."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.models.market_data import DataQualityStatus, IndicatorSnapshot, InstrumentId
from app.domain.value_objects.identifiers import (
    ConfigurationId,
    CorrelationId,
    InstrumentRuleVersionId,
    IntentId,
    PortfolioId,
    RiskDecisionId,
    RunId,
    SessionId,
    StrategyEvaluationId,
)
from app.domain.value_objects.money import (
    ensure_decimal,
    ensure_non_negative_decimal,
    ensure_positive_decimal,
    ensure_rate,
)
from app.domain.value_objects.time import ensure_utc


class TradeSide(StrEnum):
    """Supported long-only trade directions."""

    BUY = "buy"
    SELL = "sell"


class IntentType(StrEnum):
    """Version-one strategy intent types."""

    ENTRY_LONG = "entry_long"
    EXIT_LONG = "exit_long"


class IntentStatus(StrEnum):
    """Lifecycle status without hiding the original proposal."""

    PROPOSED = "proposed"
    APPROVED = "approved"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"
    EXECUTED = "executed"


class IntentOrigin(StrEnum):
    """Subsystem that owns creation of a proposed intent."""

    STRATEGY = "strategy"
    RISK_MANAGER = "risk_manager"


class RiskDecisionOutcome(StrEnum):
    """Independent risk-manager outcome."""

    APPROVED = "approved"
    REJECTED = "rejected"
    RESIZED = "resized"
    EXIT_REQUIRED = "exit_required"


class RiskDecisionPhase(StrEnum):
    """Risk boundary at which an immutable decision was made."""

    INITIAL = "initial"
    PRE_FILL = "pre_fill"
    MANDATED_EXIT = "mandated_exit"


class RationaleCode(StrEnum):
    """Stable machine-readable version-one strategy rationale codes."""

    ENTRY_VWAP_MOMENTUM_CONFIRMED = "ENTRY_VWAP_MOMENTUM_CONFIRMED"
    EXIT_CLOSE_BELOW_VWAP = "EXIT_CLOSE_BELOW_VWAP"
    EXIT_EMA_BEARISH_CROSS = "EXIT_EMA_BEARISH_CROSS"
    EXIT_STOP_TRIGGERED = "EXIT_STOP_TRIGGERED"
    EXIT_TARGET_TRIGGERED = "EXIT_TARGET_TRIGGERED"
    EXIT_MAX_HOLDING_PERIOD = "EXIT_MAX_HOLDING_PERIOD"
    EXIT_RISK_MANDATED = "EXIT_RISK_MANDATED"
    NO_SIGNAL_INCOMPLETE_CANDLE = "NO_SIGNAL_INCOMPLETE_CANDLE"
    NO_SIGNAL_WARMUP = "NO_SIGNAL_WARMUP"
    NO_SIGNAL_DATA_GAP = "NO_SIGNAL_DATA_GAP"
    NO_SIGNAL_DATA_STALE = "NO_SIGNAL_DATA_STALE"
    NO_SIGNAL_DATA_OUT_OF_ORDER = "NO_SIGNAL_DATA_OUT_OF_ORDER"
    NO_SIGNAL_DUPLICATE_CANDLE = "NO_SIGNAL_DUPLICATE_CANDLE"
    NO_SIGNAL_VWAP_UNDEFINED = "NO_SIGNAL_VWAP_UNDEFINED"
    NO_SIGNAL_CLOSE_NOT_ABOVE_VWAP = "NO_SIGNAL_CLOSE_NOT_ABOVE_VWAP"
    NO_SIGNAL_VOLUME = "NO_SIGNAL_VOLUME"
    NO_SIGNAL_TREND = "NO_SIGNAL_TREND"
    NO_SIGNAL_POSITION_EXISTS = "NO_SIGNAL_POSITION_EXISTS"
    NO_SIGNAL_PENDING_ENTRY = "NO_SIGNAL_PENDING_ENTRY"
    NO_SIGNAL_EXIT_PENDING = "NO_SIGNAL_EXIT_PENDING"
    NO_SIGNAL_KILL_SWITCH = "NO_SIGNAL_KILL_SWITCH"
    NO_SIGNAL_NO_EXIT_CONDITION = "NO_SIGNAL_NO_EXIT_CONDITION"


class StrategyEvaluationOutcome(StrEnum):
    """Pure strategy outcome before any persistence or risk decision."""

    ENTRY_PROPOSED = "entry_proposed"
    EXIT_PROPOSED = "exit_proposed"
    NO_SIGNAL = "no_signal"
    INPUT_REJECTED = "input_rejected"


class GateStatus(StrEnum):
    """Result of one explainable strategy predicate."""

    PASSED = "passed"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"


type GateOperand = Decimal | int | bool | str | None


@dataclass(frozen=True, slots=True)
class GateOutcome:
    """Immutable predicate result with exact operands."""

    gate: str
    status: GateStatus
    operands: tuple[tuple[str, GateOperand], ...] = ()

    def __post_init__(self) -> None:
        if not self.gate:
            raise ValueError("gate name must be non-empty")
        names: set[str] = set()
        for name, value in self.operands:
            if not name or name in names:
                raise ValueError("gate operand names must be non-empty and unique")
            names.add(name)
            if isinstance(value, float):
                raise TypeError("gate operands must not use binary floating point")
            if isinstance(value, Decimal):
                ensure_decimal(value, f"gate operand {name}")


@dataclass(frozen=True, slots=True)
class ProposedTradeIntent:
    """Strategy proposal containing no authoritative order quantity."""

    intent_id: IntentId
    strategy_name: str
    strategy_version: str
    context_id: RunId | SessionId
    instrument: InstrumentId
    signal_candle_timestamp: datetime
    side: TradeSide
    intent_type: IntentType
    rationale_codes: tuple[RationaleCode, ...]
    indicators: IndicatorSnapshot
    signal_candle: CompletedCandleEvent
    data_quality_status: DataQualityStatus
    configuration_id: ConfigurationId
    correlation_id: CorrelationId
    proposed_stop_distance: Decimal | None
    proposed_maximum_holding_candles: int
    created_at: datetime
    origin: IntentOrigin = IntentOrigin.STRATEGY
    status: IntentStatus = IntentStatus.PROPOSED

    def __post_init__(self) -> None:
        if not isinstance(self.intent_id, IntentId):
            raise TypeError("intent_id must be an IntentId")
        if not isinstance(self.context_id, RunId | SessionId):
            raise TypeError("context_id must be a RunId or SessionId")
        if not self.strategy_name or not self.strategy_version:
            raise ValueError("strategy identity must be complete")
        if not self.rationale_codes:
            raise ValueError("at least one rationale code is required")
        if (
            self.instrument != self.signal_candle.instrument
            or self.instrument != self.indicators.instrument
        ):
            raise ValueError("intent, candle and indicators must use the same instrument")
        ensure_utc(self.signal_candle_timestamp, "signal candle timestamp")
        ensure_utc(self.created_at, "intent creation timestamp")
        if self.signal_candle_timestamp != self.signal_candle.close_timestamp:
            raise ValueError("signal timestamp must equal the completed candle close")
        if self.proposed_stop_distance is not None:
            ensure_non_negative_decimal(self.proposed_stop_distance, "proposed stop distance")
        if self.proposed_maximum_holding_candles < 1:
            raise ValueError("proposed maximum holding candles must be positive")
        if self.status is not IntentStatus.PROPOSED:
            raise ValueError("a strategy-created intent must retain proposed status")
        risk_mandated = RationaleCode.EXIT_RISK_MANDATED in self.rationale_codes
        if self.origin is IntentOrigin.STRATEGY and risk_mandated:
            raise ValueError("strategy origin cannot own a risk-mandated exit")
        if self.origin is IntentOrigin.RISK_MANAGER and not risk_mandated:
            raise ValueError("risk-manager origin requires risk-mandated rationale")


@dataclass(frozen=True, slots=True)
class StrategyEvaluation:
    """Immutable result retained even when no trade intent is proposed."""

    evaluation_id: StrategyEvaluationId
    strategy_name: str
    strategy_version: str
    context_id: RunId | SessionId
    configuration_id: ConfigurationId
    instrument: InstrumentId
    signal_candle_timestamp: datetime
    outcome: StrategyEvaluationOutcome
    primary_rationale_code: RationaleCode
    rationale_codes: tuple[RationaleCode, ...]
    gate_outcomes: tuple[GateOutcome, ...]
    proposed_intents: tuple[ProposedTradeIntent, ...]
    data_quality_status: DataQualityStatus
    created_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.evaluation_id, StrategyEvaluationId):
            raise TypeError("evaluation_id must be a StrategyEvaluationId")
        if not isinstance(self.context_id, RunId | SessionId):
            raise TypeError("context_id must be a RunId or SessionId")
        if not self.strategy_name or not self.strategy_version:
            raise ValueError("strategy identity must be complete")
        ensure_utc(self.signal_candle_timestamp, "signal candle timestamp")
        ensure_utc(self.created_at, "evaluation creation timestamp")
        if not self.rationale_codes:
            raise ValueError("strategy evaluation requires rationale codes")
        if self.primary_rationale_code is not self.rationale_codes[0]:
            raise ValueError("primary rationale must be the first ordered rationale")
        if not self.gate_outcomes:
            raise ValueError("strategy evaluation requires gate outcomes")
        gate_names = tuple(gate.gate for gate in self.gate_outcomes)
        if len(gate_names) != len(set(gate_names)):
            raise ValueError("strategy evaluation gate names must be unique")
        proposed = self.outcome in {
            StrategyEvaluationOutcome.ENTRY_PROPOSED,
            StrategyEvaluationOutcome.EXIT_PROPOSED,
        }
        if proposed != (len(self.proposed_intents) == 1):
            raise ValueError("proposal outcome must contain exactly one proposed intent")
        if self.proposed_intents:
            intent = self.proposed_intents[0]
            if (
                intent.context_id != self.context_id
                or intent.configuration_id != self.configuration_id
                or intent.instrument != self.instrument
                or intent.signal_candle_timestamp != self.signal_candle_timestamp
            ):
                raise ValueError("strategy evaluation and proposed intent identities differ")


@dataclass(frozen=True, slots=True)
class ApprovedTradeIntent:
    """Risk-approved or resized intent with authoritative quantity."""

    proposed_intent_id: IntentId
    instrument: InstrumentId
    side: TradeSide
    approved_quantity: Decimal
    configuration_id: ConfigurationId
    approved_at: datetime

    def __post_init__(self) -> None:
        ensure_positive_decimal(self.approved_quantity, "approved quantity")
        ensure_utc(self.approved_at, "approval timestamp")


@dataclass(frozen=True, slots=True)
class RiskDecision:
    """Immutable independent assessment of a proposed intent."""

    decision_id: RiskDecisionId
    proposed_intent_id: IntentId
    portfolio_id: PortfolioId
    phase: RiskDecisionPhase
    outcome: RiskDecisionOutcome
    rule_codes: tuple[str, ...]
    approved_intent: ApprovedTradeIntent | None
    configuration_id: ConfigurationId
    instrument_rule_version_id: InstrumentRuleVersionId
    reference_price: Decimal
    stop_distance: Decimal
    current_equity: Decimal
    available_quote_balance: Decimal
    start_of_day_equity: Decimal
    daily_realised_profit_and_loss: Decimal
    current_instrument_exposure: Decimal
    consecutive_losing_completed_trades: int
    fee_rate: Decimal
    sizing_quantities: tuple[tuple[str, Decimal], ...]
    rule_facts: tuple[tuple[str, str], ...]
    decision_checksum: bytes
    decided_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.decision_id, RiskDecisionId):
            raise TypeError("decision_id must be a RiskDecisionId")
        if not isinstance(self.proposed_intent_id, IntentId):
            raise TypeError("proposed_intent_id must be an IntentId")
        if not isinstance(self.portfolio_id, PortfolioId):
            raise TypeError("portfolio_id must be a PortfolioId")
        if not isinstance(self.instrument_rule_version_id, InstrumentRuleVersionId):
            raise TypeError("instrument rule version must use its domain identifier")
        ensure_utc(self.decided_at, "risk decision timestamp")
        if not self.rule_codes:
            raise ValueError("risk decision requires at least one rule code")
        if len(self.rule_codes) != len(set(self.rule_codes)):
            raise ValueError("risk decision rule codes must be unique")
        if self.outcome is RiskDecisionOutcome.REJECTED and self.approved_intent is not None:
            raise ValueError("a rejected decision cannot include an approved intent")
        if self.outcome is not RiskDecisionOutcome.REJECTED and self.approved_intent is None:
            raise ValueError("a non-rejected decision requires an approved intent")
        if (
            self.approved_intent is not None
            and self.approved_intent.proposed_intent_id != self.proposed_intent_id
        ):
            raise ValueError("risk decision and approved intent must reference one proposal")
        if (
            self.approved_intent is not None
            and self.approved_intent.configuration_id != self.configuration_id
        ):
            raise ValueError("risk decision and approved intent must share configuration")
        ensure_positive_decimal(self.reference_price, "risk reference price")
        ensure_decimal(self.stop_distance, "risk stop distance")
        ensure_non_negative_decimal(self.current_equity, "risk current equity")
        ensure_non_negative_decimal(
            self.available_quote_balance,
            "risk available quote balance",
        )
        ensure_non_negative_decimal(self.start_of_day_equity, "start-of-day equity")
        ensure_decimal(
            self.daily_realised_profit_and_loss,
            "daily realised profit and loss",
        )
        ensure_non_negative_decimal(
            self.current_instrument_exposure,
            "current instrument exposure",
        )
        if (
            not isinstance(self.consecutive_losing_completed_trades, int)
            or isinstance(self.consecutive_losing_completed_trades, bool)
            or self.consecutive_losing_completed_trades < 0
        ):
            raise ValueError("consecutive losing completed trades must be a non-negative integer")
        ensure_rate(self.fee_rate, "risk fee rate")
        sizing_names: set[str] = set()
        for sizing_name, sizing_value in self.sizing_quantities:
            if not sizing_name or sizing_name in sizing_names:
                raise ValueError("sizing quantity names must be non-empty and unique")
            sizing_names.add(sizing_name)
            ensure_non_negative_decimal(
                sizing_value,
                f"sizing quantity {sizing_name}",
            )
        fact_names: set[str] = set()
        for fact_name, fact_value in self.rule_facts:
            if (
                not fact_name
                or fact_name in fact_names
                or not isinstance(fact_value, str)
            ):
                raise ValueError("risk rule facts must have unique names and string values")
            fact_names.add(fact_name)
        if len(self.decision_checksum) != 32:
            raise ValueError("risk decision checksum must contain 32 bytes")


@dataclass(frozen=True, slots=True)
class EntryRiskEstimate:
    """Exact entry-sizing and eligibility facts supplied to risk."""

    current_equity: Decimal
    available_quote_balance: Decimal
    stop_distance: Decimal
    estimated_buy_fill_price: Decimal
    fee_rate: Decimal = Decimal("0.0010")
    current_instrument_exposure: Decimal = Decimal(0)
    pending_entry_exists: bool = False
    data_quality_status: DataQualityStatus = DataQualityStatus.FRESH_CONTINUOUS
    leverage_requested: bool = False
    short_selling_requested: bool = False
    scaling_in_requested: bool = False

    def __post_init__(self) -> None:
        ensure_non_negative_decimal(self.current_equity, "current equity")
        ensure_non_negative_decimal(self.available_quote_balance, "available quote balance")
        ensure_decimal(self.stop_distance, "stop distance")
        ensure_positive_decimal(self.estimated_buy_fill_price, "estimated buy fill price")
        ensure_rate(self.fee_rate, "fee rate")
        ensure_non_negative_decimal(
            self.current_instrument_exposure,
            "current instrument exposure",
        )
        flags = (
            self.pending_entry_exists,
            self.leverage_requested,
            self.short_selling_requested,
            self.scaling_in_requested,
        )
        if any(not isinstance(value, bool) for value in flags):
            raise TypeError("entry risk workflow flags must be Boolean")
        if not isinstance(self.data_quality_status, DataQualityStatus):
            raise TypeError("data quality status must use DataQualityStatus")
