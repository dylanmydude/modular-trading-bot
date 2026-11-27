"""Independent version-one risk assessment and due-open rechecking."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

from app.domain.events.executable_open import (
    ExecutableOpenEvent,
    require_executable_open_event,
)
from app.domain.models.configuration import RiskLimits
from app.domain.models.intents import (
    ApprovedTradeIntent,
    EntryRiskEstimate,
    IntentOrigin,
    IntentType,
    ProposedTradeIntent,
    RationaleCode,
    RiskDecision,
    RiskDecisionOutcome,
    RiskDecisionPhase,
    TradeSide,
)
from app.domain.models.market_data import DataQualityStatus, InstrumentId, InstrumentRules
from app.domain.models.portfolio import PortfolioSnapshot, Position, PositionStatus
from app.domain.models.state import KillSwitchState, KillSwitchStatus
from app.domain.models.strategy import StrategyDecisionContext
from app.domain.value_objects.identifiers import (
    ConfigurationId,
    CorrelationId,
    IntentId,
    RiskDecisionId,
    RunId,
)
from app.domain.value_objects.money import ensure_decimal, ensure_positive_decimal
from app.domain.value_objects.time import ensure_utc
from app.risk.limits import (
    DEFAULT_RISK_LIMITS,
    maximum_instrument_notional,
)
from app.risk.position_sizing import (
    PositionSizer,
    PositionSizingInputs,
    PositionSizingResult,
)
from app.risk.rationale_codes import RiskRationaleCode, order_risk_rationales
from app.risk.state import RiskMandatedExit, RiskState

_DECISION_NAMESPACE = uuid5(NAMESPACE_URL, "modular-trading-bot/risk-decision/v1")
_INTENT_NAMESPACE = uuid5(NAMESPACE_URL, "modular-trading-bot/proposed-intent/v1")
_CORRELATION_NAMESPACE = uuid5(NAMESPACE_URL, "modular-trading-bot/strategy-correlation/v1")


@dataclass(frozen=True, slots=True)
class _DecisionFacts:
    """Canonical exact facts shared by decision construction paths."""

    reference_price: Decimal
    stop_distance: Decimal
    current_equity: Decimal
    available_quote_balance: Decimal
    current_instrument_exposure: Decimal
    fee_rate: Decimal


class RiskManager:
    """Own authoritative quantities without mutating strategy proposals."""

    def __init__(self, limits: RiskLimits = DEFAULT_RISK_LIMITS) -> None:
        if not isinstance(limits, RiskLimits):
            raise TypeError("limits must be a RiskLimits value")
        self._limits = limits
        self._position_sizer = PositionSizer(limits)

    @property
    def limits(self) -> RiskLimits:
        """Expose the immutable effective limits used by this manager."""
        return self._limits

    def assess(
        self,
        intent: ProposedTradeIntent,
        portfolio: PortfolioSnapshot,
        estimate: EntryRiskEstimate,
        instrument_rules: InstrumentRules,
        kill_switch: KillSwitchState,
        risk_state: RiskState | None = None,
    ) -> RiskDecision:
        """Approve or reject one proposed long entry using current state."""
        if not isinstance(intent, ProposedTradeIntent):
            raise TypeError("risk assessment requires a ProposedTradeIntent")
        if not isinstance(portfolio, PortfolioSnapshot):
            raise TypeError("risk assessment requires a PortfolioSnapshot")
        if not isinstance(estimate, EntryRiskEstimate):
            raise TypeError("risk assessment requires an EntryRiskEstimate")
        if not isinstance(instrument_rules, InstrumentRules):
            raise TypeError("risk assessment requires InstrumentRules")
        if not isinstance(kill_switch, KillSwitchState):
            raise TypeError("risk assessment requires KillSwitchState")

        decided_at = portfolio.observed_at
        state = self._risk_state(risk_state, portfolio, decided_at)
        facts = _DecisionFacts(
            reference_price=estimate.estimated_buy_fill_price,
            stop_distance=estimate.stop_distance,
            current_equity=estimate.current_equity,
            available_quote_balance=estimate.available_quote_balance,
            current_instrument_exposure=estimate.current_instrument_exposure,
            fee_rate=estimate.fee_rate,
        )
        rejection_codes = self._initial_entry_rejections(
            intent=intent,
            portfolio=portfolio,
            estimate=estimate,
            instrument_rules=instrument_rules,
            kill_switch=kill_switch,
            risk_state=state,
        )
        rule_facts = self._entry_rule_facts(
            portfolio=portfolio,
            data_quality_status=estimate.data_quality_status,
            proposal_data_quality_status=intent.data_quality_status,
            kill_switch=kill_switch,
            pending_entry_exists=estimate.pending_entry_exists,
            leverage_requested=estimate.leverage_requested,
            short_selling_requested=estimate.short_selling_requested,
            scaling_in_requested=estimate.scaling_in_requested,
        )
        if rejection_codes:
            return self._decision(
                proposed_intent_id=intent.intent_id,
                configuration_id=intent.configuration_id,
                portfolio=portfolio,
                instrument_rules=instrument_rules,
                phase=RiskDecisionPhase.INITIAL,
                outcome=RiskDecisionOutcome.REJECTED,
                codes=rejection_codes,
                facts=facts,
                risk_state=state,
                decided_at=decided_at,
                approved_intent=None,
                sizing=None,
                rule_facts=rule_facts,
            )

        sizing = self._position_sizer.size(
            PositionSizingInputs(
                current_equity=facts.current_equity,
                available_quote_balance=facts.available_quote_balance,
                stop_distance=facts.stop_distance,
                estimated_buy_fill_price=facts.reference_price,
                fee_rate=facts.fee_rate,
                instrument_rules=instrument_rules,
            )
        )
        if sizing.rejection_codes:
            return self._decision(
                proposed_intent_id=intent.intent_id,
                configuration_id=intent.configuration_id,
                portfolio=portfolio,
                instrument_rules=instrument_rules,
                phase=RiskDecisionPhase.INITIAL,
                outcome=RiskDecisionOutcome.REJECTED,
                codes=sizing.rejection_codes,
                facts=facts,
                risk_state=state,
                decided_at=decided_at,
                approved_intent=None,
                sizing=sizing,
                rule_facts=rule_facts,
            )
        if sizing.approved_quantity is None:
            raise AssertionError("accepted sizing must contain authoritative quantity")
        approved = ApprovedTradeIntent(
            proposed_intent_id=intent.intent_id,
            instrument=intent.instrument,
            side=TradeSide.BUY,
            approved_quantity=sizing.approved_quantity,
            configuration_id=intent.configuration_id,
            approved_at=decided_at,
        )
        return self._decision(
            proposed_intent_id=intent.intent_id,
            configuration_id=intent.configuration_id,
            portfolio=portfolio,
            instrument_rules=instrument_rules,
            phase=RiskDecisionPhase.INITIAL,
            outcome=RiskDecisionOutcome.APPROVED,
            codes=(RiskRationaleCode.APPROVE_ENTRY, *sizing.limiting_codes),
            facts=facts,
            risk_state=state,
            decided_at=decided_at,
            approved_intent=approved,
            sizing=sizing,
            rule_facts=rule_facts,
        )

    def recheck_entry(
        self,
        decision: RiskDecision,
        executable_open: ExecutableOpenEvent,
        portfolio: PortfolioSnapshot,
        instrument_rules: InstrumentRules,
        kill_switch: KillSwitchState,
        risk_state: RiskState | None = None,
        *,
        current_instrument_exposure: Decimal = Decimal(0),
        data_quality_status: DataQualityStatus = DataQualityStatus.FRESH_CONTINUOUS,
    ) -> RiskDecision:
        """Recheck a due entry at its actual open-only executable reference."""
        if not isinstance(decision, RiskDecision):
            raise TypeError("entry recheck requires a RiskDecision")
        event = require_executable_open_event(executable_open)
        if decision.phase is not RiskDecisionPhase.INITIAL:
            raise ValueError("entry recheck requires the initial risk decision")
        if decision.outcome not in {
            RiskDecisionOutcome.APPROVED,
            RiskDecisionOutcome.RESIZED,
        } or decision.approved_intent is None:
            raise ValueError("only an approved initial entry may be rechecked")
        ensure_decimal(current_instrument_exposure, "current instrument exposure")
        if current_instrument_exposure < 0:
            raise ValueError("current instrument exposure must not be negative")
        if not isinstance(data_quality_status, DataQualityStatus):
            raise TypeError("data quality status must use DataQualityStatus")

        decided_at = event.observation_timestamp
        state = self._risk_state(risk_state, portfolio, decided_at)
        available_quote_balance = self._available_quote_balance(
            portfolio,
            decision.approved_intent.instrument.quote_asset,
        )
        facts = _DecisionFacts(
            reference_price=event.executable_reference_open_price,
            stop_distance=decision.stop_distance,
            current_equity=portfolio.equity,
            available_quote_balance=available_quote_balance,
            current_instrument_exposure=current_instrument_exposure,
            fee_rate=decision.fee_rate,
        )
        rejection_codes: list[RiskRationaleCode] = []
        if event.instrument != decision.approved_intent.instrument:
            rejection_codes.append(RiskRationaleCode.REJECT_INSTRUMENT_MISMATCH)
        if instrument_rules.instrument != decision.approved_intent.instrument:
            rejection_codes.append(RiskRationaleCode.REJECT_INSTRUMENT_MISMATCH)
        if instrument_rules.version_id != decision.instrument_rule_version_id:
            rejection_codes.append(RiskRationaleCode.REJECT_INSTRUMENT_MISMATCH)
        if event.executable_reference_open_price % instrument_rules.price_tick != 0:
            rejection_codes.append(RiskRationaleCode.REJECT_INVALID_EXECUTABLE_PRICE)
        rejection_codes.extend(
            self._current_entry_rejections(
                instrument=decision.approved_intent.instrument,
                portfolio=portfolio,
                current_equity=portfolio.equity,
                current_instrument_exposure=current_instrument_exposure,
                data_quality_status=data_quality_status,
                kill_switch=kill_switch,
                risk_state=state,
            )
        )
        rule_facts = (
            *self._entry_rule_facts(
                portfolio=portfolio,
                data_quality_status=data_quality_status,
                proposal_data_quality_status=None,
                kill_switch=kill_switch,
                pending_entry_exists=False,
                leverage_requested=False,
                short_selling_requested=False,
                scaling_in_requested=False,
            ),
            (
                "executable_opening_timestamp",
                event.opening_timestamp.isoformat(timespec="microseconds"),
            ),
            ("executable_source_identity", event.source_identity),
            (
                "executable_observation_timestamp",
                event.observation_timestamp.isoformat(timespec="microseconds"),
            ),
        )
        ordered_rejections = order_risk_rationales(rejection_codes)
        if ordered_rejections:
            return self._decision(
                proposed_intent_id=decision.proposed_intent_id,
                configuration_id=decision.configuration_id,
                portfolio=portfolio,
                instrument_rules=instrument_rules,
                phase=RiskDecisionPhase.PRE_FILL,
                outcome=RiskDecisionOutcome.REJECTED,
                codes=ordered_rejections,
                facts=facts,
                risk_state=state,
                decided_at=decided_at,
                approved_intent=None,
                sizing=None,
                rule_facts=rule_facts,
            )

        sizing = self._position_sizer.size(
            PositionSizingInputs(
                current_equity=facts.current_equity,
                available_quote_balance=facts.available_quote_balance,
                stop_distance=facts.stop_distance,
                estimated_buy_fill_price=facts.reference_price,
                fee_rate=facts.fee_rate,
                instrument_rules=instrument_rules,
            )
        )
        if sizing.rejection_codes:
            return self._decision(
                proposed_intent_id=decision.proposed_intent_id,
                configuration_id=decision.configuration_id,
                portfolio=portfolio,
                instrument_rules=instrument_rules,
                phase=RiskDecisionPhase.PRE_FILL,
                outcome=RiskDecisionOutcome.REJECTED,
                codes=sizing.rejection_codes,
                facts=facts,
                risk_state=state,
                decided_at=decided_at,
                approved_intent=None,
                sizing=sizing,
                rule_facts=rule_facts,
            )
        if sizing.approved_quantity is None:
            raise AssertionError("accepted sizing must contain authoritative quantity")
        initial_quantity = decision.approved_intent.approved_quantity
        final_quantity = min(initial_quantity, sizing.approved_quantity)
        final_filter_rejections: list[RiskRationaleCode] = []
        if final_quantity < instrument_rules.minimum_quantity:
            final_filter_rejections.append(RiskRationaleCode.REJECT_MINIMUM_QUANTITY)
        if final_quantity * facts.reference_price < instrument_rules.minimum_notional:
            final_filter_rejections.append(RiskRationaleCode.REJECT_MINIMUM_NOTIONAL)
        if final_filter_rejections:
            return self._decision(
                proposed_intent_id=decision.proposed_intent_id,
                configuration_id=decision.configuration_id,
                portfolio=portfolio,
                instrument_rules=instrument_rules,
                phase=RiskDecisionPhase.PRE_FILL,
                outcome=RiskDecisionOutcome.REJECTED,
                codes=order_risk_rationales(final_filter_rejections),
                facts=facts,
                risk_state=state,
                decided_at=decided_at,
                approved_intent=None,
                sizing=sizing,
                rule_facts=rule_facts,
            )

        resized = final_quantity < initial_quantity
        outcome = RiskDecisionOutcome.RESIZED if resized else RiskDecisionOutcome.APPROVED
        primary_code = (
            RiskRationaleCode.RESIZE_ENTRY if resized else RiskRationaleCode.APPROVE_ENTRY
        )
        limiting_codes = list(sizing.limiting_codes)
        if sizing.approved_quantity > initial_quantity:
            limiting_codes.append(RiskRationaleCode.LIMIT_INITIAL_APPROVAL)
        approved = ApprovedTradeIntent(
            proposed_intent_id=decision.proposed_intent_id,
            instrument=decision.approved_intent.instrument,
            side=TradeSide.BUY,
            approved_quantity=final_quantity,
            configuration_id=decision.configuration_id,
            approved_at=decided_at,
        )
        return self._decision(
            proposed_intent_id=decision.proposed_intent_id,
            configuration_id=decision.configuration_id,
            portfolio=portfolio,
            instrument_rules=instrument_rules,
            phase=RiskDecisionPhase.PRE_FILL,
            outcome=outcome,
            codes=(primary_code, *order_risk_rationales(limiting_codes)),
            facts=facts,
            risk_state=state,
            decided_at=decided_at,
            approved_intent=approved,
            sizing=sizing,
            rule_facts=rule_facts,
            additional_sizing=(
                ("initial_approved_quantity", initial_quantity),
                ("final_approved_quantity", final_quantity),
            ),
        )

    def assess_exit(
        self,
        intent: ProposedTradeIntent,
        portfolio: PortfolioSnapshot,
        executable_reference_price: Decimal,
        instrument_rules: InstrumentRules,
        kill_switch: KillSwitchState,
        risk_state: RiskState | None = None,
        *,
        decided_at: datetime | None = None,
    ) -> RiskDecision:
        """Approve one full risk-reducing long exit despite entry-only halts."""
        if not isinstance(intent, ProposedTradeIntent):
            raise TypeError("exit assessment requires a ProposedTradeIntent")
        checked_price = ensure_positive_decimal(
            executable_reference_price,
            "executable reference price",
        )
        decision_time = portfolio.observed_at if decided_at is None else decided_at
        ensure_utc(decision_time, "exit decision timestamp")
        state = self._risk_state(risk_state, portfolio, decision_time)
        positions = self._open_positions(portfolio, intent.instrument)
        position = positions[0] if len(positions) == 1 else None
        exposure = Decimal(0) if position is None else position.quantity * checked_price
        facts = _DecisionFacts(
            reference_price=checked_price,
            stop_distance=(
                Decimal(0)
                if intent.proposed_stop_distance is None
                else intent.proposed_stop_distance
            ),
            current_equity=portfolio.equity,
            available_quote_balance=self._available_quote_balance(
                portfolio,
                intent.instrument.quote_asset,
            ),
            current_instrument_exposure=exposure,
            fee_rate=Decimal(0),
        )
        rejection_codes: list[RiskRationaleCode] = []
        if intent.intent_type is not IntentType.EXIT_LONG or intent.side is not TradeSide.SELL:
            rejection_codes.append(RiskRationaleCode.REJECT_INVALID_INTENT)
        if instrument_rules.instrument != intent.instrument:
            rejection_codes.append(RiskRationaleCode.REJECT_INSTRUMENT_MISMATCH)
        if checked_price % instrument_rules.price_tick != 0:
            rejection_codes.append(RiskRationaleCode.REJECT_INVALID_EXECUTABLE_PRICE)
        if kill_switch.portfolio_id != portfolio.portfolio_id:
            rejection_codes.append(RiskRationaleCode.REJECT_PORTFOLIO_STATE)
        if position is None:
            rejection_codes.append(RiskRationaleCode.REJECT_NO_OPEN_POSITION)
        elif position.quantity % instrument_rules.quantity_step != 0:
            rejection_codes.append(RiskRationaleCode.REJECT_INVALID_POSITION_QUANTITY)
        rule_facts = (
            ("kill_switch_status", kill_switch.status.value),
            ("daily_loss_halted", _bool_text(state.daily_loss_halted(self._limits))),
            (
                "consecutive_loss_halted",
                _bool_text(state.consecutive_loss_halted(self._limits)),
            ),
            ("risk_reducing_exit", "true"),
        )
        ordered_rejections = order_risk_rationales(rejection_codes)
        phase = (
            RiskDecisionPhase.MANDATED_EXIT
            if RationaleCode.EXIT_RISK_MANDATED in intent.rationale_codes
            else RiskDecisionPhase.INITIAL
        )
        if ordered_rejections:
            return self._decision(
                proposed_intent_id=intent.intent_id,
                configuration_id=intent.configuration_id,
                portfolio=portfolio,
                instrument_rules=instrument_rules,
                phase=phase,
                outcome=RiskDecisionOutcome.REJECTED,
                codes=ordered_rejections,
                facts=facts,
                risk_state=state,
                decided_at=decision_time,
                approved_intent=None,
                sizing=None,
                rule_facts=rule_facts,
            )
        if position is None:
            raise AssertionError("approved exit requires one open position")

        mandated = RationaleCode.EXIT_RISK_MANDATED in intent.rationale_codes
        codes: list[RiskRationaleCode] = [
            RiskRationaleCode.EXIT_MANDATED if mandated else RiskRationaleCode.APPROVE_EXIT
        ]
        if state.daily_loss_halted(self._limits) or state.consecutive_loss_halted(
            self._limits
        ):
            codes.append(RiskRationaleCode.ALLOW_EXIT_WHILE_ENTRY_HALTED)
        if kill_switch.status is not KillSwitchStatus.INACTIVE:
            codes.append(RiskRationaleCode.ALLOW_EXIT_KILL_SWITCH)
        approved = ApprovedTradeIntent(
            proposed_intent_id=intent.intent_id,
            instrument=intent.instrument,
            side=TradeSide.SELL,
            approved_quantity=position.quantity,
            configuration_id=intent.configuration_id,
            approved_at=decision_time,
        )
        return self._decision(
            proposed_intent_id=intent.intent_id,
            configuration_id=intent.configuration_id,
            portfolio=portfolio,
            instrument_rules=instrument_rules,
            phase=phase,
            outcome=(
                RiskDecisionOutcome.EXIT_REQUIRED
                if mandated
                else RiskDecisionOutcome.APPROVED
            ),
            codes=order_risk_rationales(codes),
            facts=facts,
            risk_state=state,
            decided_at=decision_time,
            approved_intent=approved,
            sizing=None,
            rule_facts=rule_facts,
            additional_sizing=(("exit_quantity", position.quantity),),
        )

    def mandate_exit(
        self,
        context: StrategyDecisionContext,
        portfolio: PortfolioSnapshot,
        executable_reference_price: Decimal,
        instrument_rules: InstrumentRules,
        kill_switch: KillSwitchState,
        risk_state: RiskState | None = None,
        *,
        strategy_name: str = "vwap_momentum",
        strategy_version: str = "1.0.0",
        maximum_holding_candles: int = 16,
    ) -> RiskMandatedExit:
        """Create and approve `EXIT_RISK_MANDATED` without a strategy signal."""
        if not isinstance(context, StrategyDecisionContext):
            raise TypeError("risk-mandated exit requires a StrategyDecisionContext")
        position = context.open_position
        if position is None:
            raise ValueError("risk-mandated exit requires an open position")
        if context.pending_exit_exists:
            raise ValueError("risk-mandated exit cannot duplicate a pending exit")
        if maximum_holding_candles < 1:
            raise ValueError("maximum holding candles must be positive")
        if not strategy_name or not strategy_version:
            raise ValueError("strategy identity must be complete")

        intent = ProposedTradeIntent(
            intent_id=_stable_exit_intent_id(
                context,
                strategy_name=strategy_name,
                strategy_version=strategy_version,
            ),
            strategy_name=strategy_name,
            strategy_version=strategy_version,
            context_id=context.context_id,
            instrument=context.candle_event.instrument,
            signal_candle_timestamp=context.candle_event.close_timestamp,
            side=TradeSide.SELL,
            intent_type=IntentType.EXIT_LONG,
            rationale_codes=(RationaleCode.EXIT_RISK_MANDATED,),
            indicators=context.indicators,
            signal_candle=context.candle_event,
            data_quality_status=context.data_quality.status,
            configuration_id=context.configuration_id,
            correlation_id=_stable_correlation_id(
                context,
                strategy_name=strategy_name,
                strategy_version=strategy_version,
            ),
            proposed_stop_distance=(
                position.average_entry_price - position.fixed_stop_price
            ),
            proposed_maximum_holding_candles=maximum_holding_candles,
            created_at=context.evaluated_at,
            origin=IntentOrigin.RISK_MANAGER,
        )
        decision = self.assess_exit(
            intent,
            portfolio,
            executable_reference_price,
            instrument_rules,
            kill_switch,
            risk_state,
            decided_at=context.evaluated_at,
        )
        if decision.outcome is not RiskDecisionOutcome.EXIT_REQUIRED:
            raise ValueError("risk-mandated exit could not be approved safely")
        return RiskMandatedExit(intent=intent, decision=decision)

    def _initial_entry_rejections(
        self,
        *,
        intent: ProposedTradeIntent,
        portfolio: PortfolioSnapshot,
        estimate: EntryRiskEstimate,
        instrument_rules: InstrumentRules,
        kill_switch: KillSwitchState,
        risk_state: RiskState,
    ) -> tuple[RiskRationaleCode, ...]:
        codes: list[RiskRationaleCode] = []
        if intent.intent_type is not IntentType.ENTRY_LONG:
            codes.append(RiskRationaleCode.REJECT_INVALID_INTENT)
        if intent.side is not TradeSide.BUY or estimate.short_selling_requested:
            codes.append(RiskRationaleCode.REJECT_SHORT_SELLING)
        if intent.origin is not IntentOrigin.STRATEGY:
            codes.append(RiskRationaleCode.REJECT_INVALID_INTENT)
        if instrument_rules.instrument != intent.instrument:
            codes.append(RiskRationaleCode.REJECT_INSTRUMENT_MISMATCH)
        if estimate.current_equity != portfolio.equity:
            codes.append(RiskRationaleCode.REJECT_PORTFOLIO_STATE)
        if estimate.available_quote_balance != self._available_quote_balance(
            portfolio,
            intent.instrument.quote_asset,
        ):
            codes.append(RiskRationaleCode.REJECT_PORTFOLIO_STATE)
        if estimate.estimated_buy_fill_price % instrument_rules.price_tick != 0:
            codes.append(RiskRationaleCode.REJECT_INVALID_EXECUTABLE_PRICE)
        if intent.data_quality_status is DataQualityStatus.STALE:
            codes.append(RiskRationaleCode.REJECT_STALE_DATA)
        elif intent.data_quality_status is not DataQualityStatus.FRESH_CONTINUOUS:
            codes.append(RiskRationaleCode.REJECT_INVALID_DATA)
        if intent.proposed_stop_distance is None:
            codes.append(RiskRationaleCode.REJECT_NON_POSITIVE_STOP)
        elif intent.proposed_stop_distance != estimate.stop_distance:
            codes.append(RiskRationaleCode.REJECT_STOP_DISTANCE_MISMATCH)
        if estimate.stop_distance <= 0:
            codes.append(RiskRationaleCode.REJECT_NON_POSITIVE_STOP)
        if estimate.pending_entry_exists:
            codes.append(RiskRationaleCode.REJECT_PENDING_ENTRY)
        if estimate.leverage_requested:
            codes.append(RiskRationaleCode.REJECT_LEVERAGE)
        if estimate.scaling_in_requested:
            codes.append(RiskRationaleCode.REJECT_SCALING_IN)
        codes.extend(
            self._current_entry_rejections(
                instrument=intent.instrument,
                portfolio=portfolio,
                current_equity=estimate.current_equity,
                current_instrument_exposure=estimate.current_instrument_exposure,
                data_quality_status=estimate.data_quality_status,
                kill_switch=kill_switch,
                risk_state=risk_state,
            )
        )
        return order_risk_rationales(codes)

    def _current_entry_rejections(
        self,
        *,
        instrument: InstrumentId,
        portfolio: PortfolioSnapshot,
        current_equity: Decimal,
        current_instrument_exposure: Decimal,
        data_quality_status: DataQualityStatus,
        kill_switch: KillSwitchState,
        risk_state: RiskState,
    ) -> list[RiskRationaleCode]:
        codes: list[RiskRationaleCode] = []
        if data_quality_status is DataQualityStatus.STALE:
            codes.append(RiskRationaleCode.REJECT_STALE_DATA)
        elif data_quality_status is not DataQualityStatus.FRESH_CONTINUOUS:
            codes.append(RiskRationaleCode.REJECT_INVALID_DATA)
        if kill_switch.status is not KillSwitchStatus.INACTIVE:
            codes.append(RiskRationaleCode.REJECT_KILL_SWITCH)
        if kill_switch.portfolio_id != portfolio.portfolio_id:
            codes.append(RiskRationaleCode.REJECT_PORTFOLIO_STATE)
        if risk_state.daily_loss_halted(self._limits):
            codes.append(RiskRationaleCode.REJECT_DAILY_LOSS_HALT)
        if risk_state.consecutive_loss_halted(self._limits):
            codes.append(RiskRationaleCode.REJECT_CONSECUTIVE_LOSS_HALT)
        matching_positions = tuple(
            position
            for position in portfolio.positions
            if position.instrument == instrument and position.status is PositionStatus.OPEN
        )
        if matching_positions:
            codes.extend(
                (
                    RiskRationaleCode.REJECT_EXISTING_POSITION,
                    RiskRationaleCode.REJECT_SCALING_IN,
                )
            )
        if current_instrument_exposure > 0:
            codes.append(RiskRationaleCode.REJECT_SCALING_IN)
        notional_limit = maximum_instrument_notional(current_equity, self._limits)
        if (
            current_instrument_exposure > 0
            and current_instrument_exposure >= notional_limit
        ):
            codes.append(RiskRationaleCode.REJECT_MAXIMUM_EXPOSURE)
        return codes

    def _risk_state(
        self,
        risk_state: RiskState | None,
        portfolio: PortfolioSnapshot,
        boundary_at: datetime,
    ) -> RiskState:
        state = (
            RiskState.start(
                portfolio_id=portfolio.portfolio_id,
                current_equity=portfolio.equity,
                started_at=boundary_at,
            )
            if risk_state is None
            else risk_state
        )
        if state.portfolio_id != portfolio.portfolio_id:
            raise ValueError("risk state and portfolio identities differ")
        return state.at_boundary(
            boundary_at=boundary_at,
            current_equity=portfolio.equity,
        )

    @staticmethod
    def _open_positions(
        portfolio: PortfolioSnapshot,
        instrument: InstrumentId,
    ) -> tuple[Position, ...]:
        return tuple(
            position
            for position in portfolio.positions
            if position.instrument == instrument and position.status is PositionStatus.OPEN
        )

    @staticmethod
    def _available_quote_balance(portfolio: PortfolioSnapshot, quote_asset: str) -> Decimal:
        matches = tuple(
            balance.available for balance in portfolio.balances if balance.asset == quote_asset
        )
        if len(matches) != 1:
            return Decimal(0)
        return matches[0]

    def _entry_rule_facts(
        self,
        *,
        portfolio: PortfolioSnapshot,
        data_quality_status: DataQualityStatus,
        proposal_data_quality_status: DataQualityStatus | None,
        kill_switch: KillSwitchState,
        pending_entry_exists: bool,
        leverage_requested: bool,
        short_selling_requested: bool,
        scaling_in_requested: bool,
    ) -> tuple[tuple[str, str], ...]:
        return (
            ("data_quality_status", data_quality_status.value),
            (
                "proposal_data_quality_status",
                (
                    data_quality_status.value
                    if proposal_data_quality_status is None
                    else proposal_data_quality_status.value
                ),
            ),
            ("kill_switch_status", kill_switch.status.value),
            ("pending_entry_exists", _bool_text(pending_entry_exists)),
            ("leverage_requested", _bool_text(leverage_requested)),
            ("short_selling_requested", _bool_text(short_selling_requested)),
            ("scaling_in_requested", _bool_text(scaling_in_requested)),
            ("portfolio_observed_at", portfolio.observed_at.isoformat(timespec="microseconds")),
        )

    def _decision(
        self,
        *,
        proposed_intent_id: IntentId,
        configuration_id: ConfigurationId,
        portfolio: PortfolioSnapshot,
        instrument_rules: InstrumentRules,
        phase: RiskDecisionPhase,
        outcome: RiskDecisionOutcome,
        codes: tuple[RiskRationaleCode, ...],
        facts: _DecisionFacts,
        risk_state: RiskState,
        decided_at: datetime,
        approved_intent: ApprovedTradeIntent | None,
        sizing: PositionSizingResult | None,
        rule_facts: tuple[tuple[str, str], ...],
        additional_sizing: tuple[tuple[str, Decimal], ...] = (),
    ) -> RiskDecision:
        if not isinstance(configuration_id, ConfigurationId):
            raise TypeError("configuration_id must be a ConfigurationId")
        ordered_codes = order_risk_rationales(codes)
        sizing_quantities = _sizing_quantities(sizing) + additional_sizing
        payload = {
            "approved_quantity": (
                None
                if approved_intent is None
                else _decimal_text(approved_intent.approved_quantity)
            ),
            "available_quote_balance": _decimal_text(facts.available_quote_balance),
            "configuration_id": str(configuration_id),
            "consecutive_losing_completed_trades": (
                risk_state.consecutive_losing_completed_trades
            ),
            "current_equity": _decimal_text(facts.current_equity),
            "current_instrument_exposure": _decimal_text(
                facts.current_instrument_exposure
            ),
            "daily_realised_profit_and_loss": _decimal_text(
                risk_state.daily_realised_profit_and_loss
            ),
            "decided_at": decided_at.isoformat(timespec="microseconds"),
            "fee_rate": _decimal_text(facts.fee_rate),
            "instrument_rule_version_id": str(instrument_rules.version_id),
            "outcome": outcome.value,
            "phase": phase.value,
            "portfolio_id": str(portfolio.portfolio_id),
            "proposed_intent_id": str(proposed_intent_id),
            "reference_price": _decimal_text(facts.reference_price),
            "rule_codes": [code.value for code in ordered_codes],
            "rule_facts": list(rule_facts),
            "sizing_quantities": [
                (name, _decimal_text(value)) for name, value in sizing_quantities
            ],
            "start_of_day_equity": _decimal_text(risk_state.start_of_day_equity),
            "stop_distance": _decimal_text(facts.stop_distance),
        }
        canonical = json.dumps(
            payload,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        checksum = hashlib.sha256(canonical).digest()
        return RiskDecision(
            decision_id=RiskDecisionId.from_stable_key(
                _DECISION_NAMESPACE,
                checksum.hex(),
            ),
            proposed_intent_id=proposed_intent_id,
            portfolio_id=portfolio.portfolio_id,
            phase=phase,
            outcome=outcome,
            rule_codes=tuple(code.value for code in ordered_codes),
            approved_intent=approved_intent,
            configuration_id=configuration_id,
            instrument_rule_version_id=instrument_rules.version_id,
            reference_price=facts.reference_price,
            stop_distance=facts.stop_distance,
            current_equity=facts.current_equity,
            available_quote_balance=facts.available_quote_balance,
            start_of_day_equity=risk_state.start_of_day_equity,
            daily_realised_profit_and_loss=risk_state.daily_realised_profit_and_loss,
            current_instrument_exposure=facts.current_instrument_exposure,
            consecutive_losing_completed_trades=(
                risk_state.consecutive_losing_completed_trades
            ),
            fee_rate=facts.fee_rate,
            sizing_quantities=sizing_quantities,
            rule_facts=rule_facts,
            decision_checksum=checksum,
            decided_at=decided_at,
        )


def _sizing_quantities(
    sizing: PositionSizingResult | None,
) -> tuple[tuple[str, Decimal], ...]:
    if sizing is None:
        return ()
    values: list[tuple[str, Decimal]] = []
    optional_values = (
        ("risk_quantity", sizing.risk_quantity),
        ("notional_quantity", sizing.notional_quantity),
        ("affordable_quantity", sizing.affordable_quantity),
    )
    values.extend((name, value) for name, value in optional_values if value is not None)
    values.extend(
        (
            ("unrounded_quantity", sizing.unrounded_quantity),
            ("rounded_quantity", sizing.rounded_quantity),
            ("estimated_notional", sizing.estimated_notional),
        )
    )
    return tuple(values)


def _decimal_text(value: Decimal) -> str:
    if value == 0:
        return "0"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _bool_text(value: bool) -> str:
    return "true" if value else "false"


def _stable_exit_intent_id(
    context: StrategyDecisionContext,
    *,
    strategy_name: str,
    strategy_version: str,
) -> IntentId:
    key = "|".join(
        (
            _boundary_key(context, strategy_name, strategy_version),
            TradeSide.SELL.value,
            IntentType.EXIT_LONG.value,
        )
    )
    return IntentId.from_stable_key(_INTENT_NAMESPACE, key)


def _stable_correlation_id(
    context: StrategyDecisionContext,
    *,
    strategy_name: str,
    strategy_version: str,
) -> CorrelationId:
    return CorrelationId.from_stable_key(
        _CORRELATION_NAMESPACE,
        _boundary_key(context, strategy_name, strategy_version),
    )


def _boundary_key(
    context: StrategyDecisionContext,
    strategy_name: str,
    strategy_version: str,
) -> str:
    context_kind = "run" if isinstance(context.context_id, RunId) else "session"
    return "|".join(
        (
            context_kind,
            str(context.context_id),
            strategy_name,
            strategy_version,
            str(context.configuration_id),
            str(context.candle_event.instrument),
            context.candle_event.close_timestamp.isoformat(timespec="microseconds"),
        )
    )


__all__ = ["RiskManager"]
