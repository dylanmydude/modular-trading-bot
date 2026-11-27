"""Shared immutable identity and parameter helpers for strategy evaluation."""

from dataclasses import dataclass
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

from app.domain.models.intents import IntentType, TradeSide
from app.domain.models.strategy import StrategyDecisionContext
from app.domain.value_objects.identifiers import (
    CorrelationId,
    IntentId,
    RunId,
    SessionId,
    StrategyEvaluationId,
)
from app.domain.value_objects.money import ensure_positive_decimal

_EVALUATION_NAMESPACE = uuid5(NAMESPACE_URL, "modular-trading-bot/strategy-evaluation/v1")
_INTENT_NAMESPACE = uuid5(NAMESPACE_URL, "modular-trading-bot/proposed-intent/v1")
_CORRELATION_NAMESPACE = uuid5(NAMESPACE_URL, "modular-trading-bot/strategy-correlation/v1")


@dataclass(frozen=True, slots=True)
class VwapMomentumParameters:
    """Configurable numeric values whose defaults define version one."""

    volume_multiplier: Decimal = Decimal("1.5")
    stop_loss_atr_multiple: Decimal = Decimal("1.5")
    maximum_holding_candles: int = 16

    def __post_init__(self) -> None:
        ensure_positive_decimal(self.volume_multiplier, "volume multiplier")
        ensure_positive_decimal(self.stop_loss_atr_multiple, "stop-loss ATR multiple")
        if (
            not isinstance(self.maximum_holding_candles, int)
            or isinstance(self.maximum_holding_candles, bool)
            or self.maximum_holding_candles <= 0
        ):
            raise ValueError("maximum holding candles must be a positive integer")


def stable_evaluation_id(
    context: StrategyDecisionContext,
    *,
    strategy_name: str,
    strategy_version: str,
) -> StrategyEvaluationId:
    """Derive the natural evaluation identity for one completed boundary."""
    key = _boundary_key(context, strategy_name, strategy_version)
    return StrategyEvaluationId.from_stable_key(_EVALUATION_NAMESPACE, key)


def stable_intent_id(
    context: StrategyDecisionContext,
    *,
    strategy_name: str,
    strategy_version: str,
    side: TradeSide,
    intent_type: IntentType,
) -> IntentId:
    """Derive one stable proposal identity without quantity or execution state."""
    key = "|".join(
        (
            _boundary_key(context, strategy_name, strategy_version),
            side.value,
            intent_type.value,
        )
    )
    return IntentId.from_stable_key(_INTENT_NAMESPACE, key)


def stable_correlation_id(
    context: StrategyDecisionContext,
    *,
    strategy_name: str,
    strategy_version: str,
) -> CorrelationId:
    """Derive a stable correlation identity shared by one strategy boundary."""
    key = _boundary_key(context, strategy_name, strategy_version)
    return CorrelationId.from_stable_key(_CORRELATION_NAMESPACE, key)


def _boundary_key(
    context: StrategyDecisionContext,
    strategy_name: str,
    strategy_version: str,
) -> str:
    context_kind = "run" if isinstance(context.context_id, RunId) else "session"
    if not isinstance(context.context_id, RunId | SessionId):
        raise TypeError("context identity must be a RunId or SessionId")
    close_timestamp = context.candle_event.close_timestamp.isoformat(timespec="microseconds")
    return "|".join(
        (
            context_kind,
            str(context.context_id),
            strategy_name,
            strategy_version,
            str(context.configuration_id),
            str(context.candle_event.instrument),
            close_timestamp,
        )
    )
