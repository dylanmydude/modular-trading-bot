"""Fixed version-one VWAP momentum strategy."""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext

from app.domain.models.intents import (
    GateOperand,
    GateOutcome,
    GateStatus,
    IntentOrigin,
    IntentType,
    ProposedTradeIntent,
    RationaleCode,
    StrategyEvaluation,
    StrategyEvaluationOutcome,
    TradeSide,
)
from app.domain.models.market_data import DataQualityStatus
from app.domain.models.state import KillSwitchStatus
from app.domain.models.strategy import StrategyDecisionContext
from app.strategies.base import (
    VwapMomentumParameters,
    stable_correlation_id,
    stable_evaluation_id,
    stable_intent_id,
)
from app.strategies.decision_context import require_strategy_decision_context
from app.strategies.rationale_codes import (
    order_exit_rationales,
    order_no_signal_rationales,
)


class VwapMomentumStrategy:
    """Produce explainable proposals without sizing, risk or execution authority."""

    name = "vwap_momentum"
    version = "1.0.0"

    def __init__(self, parameters: VwapMomentumParameters | None = None) -> None:
        self._parameters = parameters or VwapMomentumParameters()
        self._decimal_context = Context(prec=38, rounding=ROUND_HALF_EVEN)

    def evaluate(self, context: StrategyDecisionContext) -> StrategyEvaluation:
        """Evaluate exactly one completed-candle-derived immutable context."""
        checked = require_strategy_decision_context(context)
        if (
            checked.data_quality.status is DataQualityStatus.DUPLICATE
            or not checked.data_quality.new_candle
        ):
            gates = (
                _gate(
                    "new_unprocessed_candle",
                    False,
                    new_candle=checked.data_quality.new_candle,
                ),
            )
            return self._evaluation(
                checked,
                outcome=StrategyEvaluationOutcome.INPUT_REJECTED,
                rationale_codes=(RationaleCode.NO_SIGNAL_DUPLICATE_CANDLE,),
                gates=gates,
            )
        if checked.open_position is not None:
            return self._evaluate_exit(checked)
        return self._evaluate_entry(checked)

    def _evaluate_entry(self, context: StrategyDecisionContext) -> StrategyEvaluation:
        indicators = context.indicators
        quality = context.data_quality
        candle = context.candle_event

        fresh = quality.fresh and quality.status is not DataQualityStatus.STALE
        continuous = (
            quality.continuous
            and indicators.continuous
            and quality.status not in {DataQualityStatus.GAP, DataQualityStatus.CONFLICT}
        )
        chronological = (
            quality.chronological
            and quality.status is not DataQualityStatus.OUT_OF_ORDER
        )
        session_complete = quality.current_session_complete
        required_non_vwap_values = (
            indicators.ema_9,
            indicators.previous_ema_9,
            indicators.ema_21,
            indicators.previous_volume_average_20,
            indicators.atr_14,
        )
        non_vwap_values_defined = all(value is not None for value in required_non_vwap_values)
        indicator_readiness = indicators.ready or (
            indicators.daily_vwap is None and non_vwap_values_defined
        )
        warmed_up = (
            quality.warmed_up
            and quality.status is not DataQualityStatus.WARMING_UP
            and indicator_readiness
            and non_vwap_values_defined
        )

        vwap_defined = indicators.daily_vwap is not None
        close_above_vwap = (
            None
            if indicators.daily_vwap is None
            else candle.close > indicators.daily_vwap
        )
        fast_above_slow = (
            None
            if indicators.ema_9 is None or indicators.ema_21 is None
            else indicators.ema_9 > indicators.ema_21
        )
        fast_rising = (
            None
            if indicators.ema_9 is None or indicators.previous_ema_9 is None
            else indicators.ema_9 > indicators.previous_ema_9
        )
        volume_average_defined = indicators.previous_volume_average_20 is not None
        volume_threshold = self._volume_threshold(indicators.previous_volume_average_20)
        volume_confirmed = (
            None if volume_threshold is None else candle.volume >= volume_threshold
        )
        atr_defined = indicators.atr_14 is not None
        kill_switch_inactive = context.kill_switch_status is KillSwitchStatus.INACTIVE

        gates = (
            _gate("completed_15_minute_candle", True, closed=candle.closed),
            _gate("fresh_data", fresh, status=quality.status.value),
            _gate("continuous_data", continuous, continuous=quality.continuous),
            _gate("chronological_data", chronological, chronological=quality.chronological),
            _gate("complete_utc_session", session_complete),
            _gate("indicator_warmup", warmed_up, snapshot_ready=indicators.ready),
            _gate("vwap_defined", vwap_defined, daily_vwap=indicators.daily_vwap),
            _gate(
                "close_strictly_above_vwap",
                close_above_vwap,
                close=candle.close,
                daily_vwap=indicators.daily_vwap,
            ),
            _gate(
                "ema_9_strictly_above_ema_21",
                fast_above_slow,
                ema_9=indicators.ema_9,
                ema_21=indicators.ema_21,
            ),
            _gate(
                "ema_9_strictly_rising",
                fast_rising,
                ema_9=indicators.ema_9,
                previous_ema_9=indicators.previous_ema_9,
            ),
            _gate(
                "previous_20_volume_average_defined",
                volume_average_defined,
                previous_average=indicators.previous_volume_average_20,
            ),
            _gate(
                "volume_at_or_above_threshold",
                volume_confirmed,
                current_volume=candle.volume,
                previous_average=indicators.previous_volume_average_20,
                multiplier=self._parameters.volume_multiplier,
                threshold=volume_threshold,
            ),
            _gate("atr_14_defined", atr_defined, atr_14=indicators.atr_14),
            _gate("no_open_position", True),
            _gate("no_pending_entry", not context.pending_entry_exists),
            _gate(
                "kill_switch_inactive",
                kill_switch_inactive,
                status=context.kill_switch_status.value,
            ),
        )

        failed_codes: list[RationaleCode] = []
        if not fresh:
            failed_codes.append(RationaleCode.NO_SIGNAL_DATA_STALE)
        if not continuous or (
            not session_complete and quality.status is DataQualityStatus.GAP
        ):
            failed_codes.append(RationaleCode.NO_SIGNAL_DATA_GAP)
        if not chronological:
            failed_codes.append(RationaleCode.NO_SIGNAL_DATA_OUT_OF_ORDER)
        if not warmed_up or (
            not session_complete and quality.status is not DataQualityStatus.GAP
        ):
            failed_codes.append(RationaleCode.NO_SIGNAL_WARMUP)
        if not vwap_defined:
            failed_codes.append(RationaleCode.NO_SIGNAL_VWAP_UNDEFINED)
        if not kill_switch_inactive:
            failed_codes.append(RationaleCode.NO_SIGNAL_KILL_SWITCH)
        if context.pending_entry_exists:
            failed_codes.append(RationaleCode.NO_SIGNAL_PENDING_ENTRY)
        if close_above_vwap is False:
            failed_codes.append(RationaleCode.NO_SIGNAL_CLOSE_NOT_ABOVE_VWAP)
        if fast_above_slow is not True or fast_rising is not True:
            failed_codes.append(RationaleCode.NO_SIGNAL_TREND)
        if volume_confirmed is False:
            failed_codes.append(RationaleCode.NO_SIGNAL_VOLUME)

        rationale_codes = order_no_signal_rationales(failed_codes)
        if rationale_codes:
            return self._evaluation(
                context,
                outcome=StrategyEvaluationOutcome.NO_SIGNAL,
                rationale_codes=rationale_codes,
                gates=gates,
            )

        if indicators.atr_14 is None:
            raise AssertionError("entry readiness allowed an unavailable ATR")
        with localcontext(self._decimal_context):
            proposed_stop_distance = (
                indicators.atr_14 * self._parameters.stop_loss_atr_multiple
            )
        intent = self._intent(
            context,
            side=TradeSide.BUY,
            intent_type=IntentType.ENTRY_LONG,
            rationale_codes=(RationaleCode.ENTRY_VWAP_MOMENTUM_CONFIRMED,),
            proposed_stop_distance=proposed_stop_distance,
        )
        return self._evaluation(
            context,
            outcome=StrategyEvaluationOutcome.ENTRY_PROPOSED,
            rationale_codes=(RationaleCode.ENTRY_VWAP_MOMENTUM_CONFIRMED,),
            gates=gates,
            intent=intent,
        )

    def _evaluate_exit(self, context: StrategyDecisionContext) -> StrategyEvaluation:
        position = context.open_position
        if position is None:
            raise AssertionError("exit evaluation requires an open position")
        indicators = context.indicators
        candle = context.candle_event

        close_below_vwap = (
            None
            if indicators.daily_vwap is None
            else candle.close < indicators.daily_vwap
        )
        previous_ema_9 = indicators.previous_ema_9
        previous_ema_21 = indicators.previous_ema_21
        current_ema_9 = indicators.ema_9
        current_ema_21 = indicators.ema_21
        if (
            previous_ema_9 is None
            or previous_ema_21 is None
            or current_ema_9 is None
            or current_ema_21 is None
        ):
            ema_cross = None
        else:
            ema_cross = (
                previous_ema_9 >= previous_ema_21
                and current_ema_9 < current_ema_21
            )
        stop_triggered = candle.low <= position.fixed_stop_price
        target_triggered = candle.high >= position.fixed_target_price
        maximum_holding_reached = (
            position.completed_holding_candles
            >= self._parameters.maximum_holding_candles
        )

        gates = (
            _gate("no_pending_exit", not context.pending_exit_exists),
            _gate(
                "close_strictly_below_vwap",
                close_below_vwap,
                close=candle.close,
                daily_vwap=indicators.daily_vwap,
            ),
            _gate(
                "ema_9_bearish_cross",
                ema_cross,
                previous_ema_9=indicators.previous_ema_9,
                previous_ema_21=indicators.previous_ema_21,
                ema_9=indicators.ema_9,
                ema_21=indicators.ema_21,
            ),
            _gate(
                "fixed_stop_touched",
                stop_triggered,
                candle_low=candle.low,
                fixed_stop=position.fixed_stop_price,
            ),
            _gate(
                "fixed_target_touched",
                target_triggered,
                candle_high=candle.high,
                fixed_target=position.fixed_target_price,
            ),
            _gate(
                "maximum_holding_period_reached",
                maximum_holding_reached,
                completed_holding_candles=position.completed_holding_candles,
                maximum_holding_candles=self._parameters.maximum_holding_candles,
            ),
            _gate("risk_mandated_exit", None, owner="risk_manager"),
        )

        if context.pending_exit_exists:
            return self._evaluation(
                context,
                outcome=StrategyEvaluationOutcome.NO_SIGNAL,
                rationale_codes=(RationaleCode.NO_SIGNAL_EXIT_PENDING,),
                gates=gates,
            )

        matched: list[RationaleCode] = []
        if stop_triggered:
            matched.append(RationaleCode.EXIT_STOP_TRIGGERED)
        if target_triggered:
            matched.append(RationaleCode.EXIT_TARGET_TRIGGERED)
        if close_below_vwap:
            matched.append(RationaleCode.EXIT_CLOSE_BELOW_VWAP)
        if ema_cross:
            matched.append(RationaleCode.EXIT_EMA_BEARISH_CROSS)
        if maximum_holding_reached:
            matched.append(RationaleCode.EXIT_MAX_HOLDING_PERIOD)
        exit_codes = order_exit_rationales(matched)

        if exit_codes:
            stop_distance = position.average_entry_price - position.fixed_stop_price
            intent = self._intent(
                context,
                side=TradeSide.SELL,
                intent_type=IntentType.EXIT_LONG,
                rationale_codes=exit_codes,
                proposed_stop_distance=stop_distance,
            )
            return self._evaluation(
                context,
                outcome=StrategyEvaluationOutcome.EXIT_PROPOSED,
                rationale_codes=exit_codes,
                gates=gates,
                intent=intent,
            )

        no_signal_codes: list[RationaleCode] = []
        if context.data_quality.status is DataQualityStatus.STALE:
            no_signal_codes.append(RationaleCode.NO_SIGNAL_DATA_STALE)
        if context.data_quality.status in {
            DataQualityStatus.GAP,
            DataQualityStatus.CONFLICT,
        }:
            no_signal_codes.append(RationaleCode.NO_SIGNAL_DATA_GAP)
        if context.data_quality.status is DataQualityStatus.OUT_OF_ORDER:
            no_signal_codes.append(RationaleCode.NO_SIGNAL_DATA_OUT_OF_ORDER)
        if indicators.daily_vwap is None:
            no_signal_codes.append(RationaleCode.NO_SIGNAL_VWAP_UNDEFINED)
        if ema_cross is None:
            no_signal_codes.extend(
                (RationaleCode.NO_SIGNAL_WARMUP, RationaleCode.NO_SIGNAL_TREND)
            )
        if self._entry_market_conditions_pass(context):
            no_signal_codes.append(RationaleCode.NO_SIGNAL_POSITION_EXISTS)
        no_signal_codes.append(RationaleCode.NO_SIGNAL_NO_EXIT_CONDITION)
        rationale_codes = order_no_signal_rationales(no_signal_codes)
        return self._evaluation(
            context,
            outcome=StrategyEvaluationOutcome.NO_SIGNAL,
            rationale_codes=rationale_codes,
            gates=gates,
        )

    def _entry_market_conditions_pass(self, context: StrategyDecisionContext) -> bool:
        indicators = context.indicators
        quality = context.data_quality
        if (
            quality.status is not DataQualityStatus.FRESH_CONTINUOUS
            or not quality.fresh
            or not quality.continuous
            or not quality.chronological
            or not quality.new_candle
            or not quality.current_session_complete
            or not quality.warmed_up
            or not indicators.ready
            or not indicators.continuous
            or indicators.daily_vwap is None
            or indicators.ema_9 is None
            or indicators.previous_ema_9 is None
            or indicators.ema_21 is None
            or indicators.previous_volume_average_20 is None
            or indicators.atr_14 is None
        ):
            return False
        threshold = self._volume_threshold(indicators.previous_volume_average_20)
        return bool(
            context.candle_event.close > indicators.daily_vwap
            and indicators.ema_9 > indicators.ema_21
            and indicators.ema_9 > indicators.previous_ema_9
            and threshold is not None
            and context.candle_event.volume >= threshold
            and not context.pending_entry_exists
            and context.kill_switch_status is KillSwitchStatus.INACTIVE
        )

    def _volume_threshold(self, average: Decimal | None) -> Decimal | None:
        if average is None:
            return None
        with localcontext(self._decimal_context):
            return average * self._parameters.volume_multiplier

    def _intent(
        self,
        context: StrategyDecisionContext,
        *,
        side: TradeSide,
        intent_type: IntentType,
        rationale_codes: tuple[RationaleCode, ...],
        proposed_stop_distance: Decimal,
    ) -> ProposedTradeIntent:
        return ProposedTradeIntent(
            intent_id=stable_intent_id(
                context,
                strategy_name=self.name,
                strategy_version=self.version,
                side=side,
                intent_type=intent_type,
            ),
            strategy_name=self.name,
            strategy_version=self.version,
            context_id=context.context_id,
            instrument=context.candle_event.instrument,
            signal_candle_timestamp=context.candle_event.close_timestamp,
            side=side,
            intent_type=intent_type,
            rationale_codes=rationale_codes,
            indicators=context.indicators,
            signal_candle=context.candle_event,
            data_quality_status=context.data_quality.status,
            configuration_id=context.configuration_id,
            correlation_id=stable_correlation_id(
                context,
                strategy_name=self.name,
                strategy_version=self.version,
            ),
            proposed_stop_distance=proposed_stop_distance,
            proposed_maximum_holding_candles=self._parameters.maximum_holding_candles,
            created_at=context.evaluated_at,
            origin=IntentOrigin.STRATEGY,
        )

    def _evaluation(
        self,
        context: StrategyDecisionContext,
        *,
        outcome: StrategyEvaluationOutcome,
        rationale_codes: tuple[RationaleCode, ...],
        gates: tuple[GateOutcome, ...],
        intent: ProposedTradeIntent | None = None,
    ) -> StrategyEvaluation:
        return StrategyEvaluation(
            evaluation_id=stable_evaluation_id(
                context,
                strategy_name=self.name,
                strategy_version=self.version,
            ),
            strategy_name=self.name,
            strategy_version=self.version,
            context_id=context.context_id,
            configuration_id=context.configuration_id,
            instrument=context.candle_event.instrument,
            signal_candle_timestamp=context.candle_event.close_timestamp,
            outcome=outcome,
            primary_rationale_code=rationale_codes[0],
            rationale_codes=rationale_codes,
            gate_outcomes=gates,
            proposed_intents=() if intent is None else (intent,),
            data_quality_status=context.data_quality.status,
            created_at=context.evaluated_at,
        )


def _gate(
    name: str,
    result: bool | None,
    **operands: GateOperand,
) -> GateOutcome:
    status = (
        GateStatus.UNAVAILABLE
        if result is None
        else GateStatus.PASSED
        if result
        else GateStatus.FAILED
    )
    return GateOutcome(gate=name, status=status, operands=tuple(operands.items()))
