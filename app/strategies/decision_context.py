"""Runtime boundary for completed-candle-derived strategy contexts."""

from app.domain.models.strategy import DecisionDataQuality, StrategyDecisionContext


def require_strategy_decision_context(value: object) -> StrategyDecisionContext:
    """Reject executable-open events and every other non-decision input."""
    if type(value) is not StrategyDecisionContext:
        raise TypeError("VwapMomentumStrategy requires a StrategyDecisionContext")
    return value


__all__ = [
    "DecisionDataQuality",
    "StrategyDecisionContext",
    "require_strategy_decision_context",
]
