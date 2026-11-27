"""Completed-candle-derived strategy contract."""

from typing import Protocol

from app.domain.models.intents import StrategyEvaluation
from app.domain.models.strategy import StrategyDecisionContext


class Strategy(Protocol):
    """Propose trade intents without access to risk or execution adapters."""

    @property
    def name(self) -> str:
        """Return the stable strategy name."""
        ...

    @property
    def version(self) -> str:
        """Return the immutable strategy ruleset version."""
        ...

    def evaluate(self, context: StrategyDecisionContext) -> StrategyEvaluation:
        """Return one immutable explanation with at most one proposed intent."""
        ...
