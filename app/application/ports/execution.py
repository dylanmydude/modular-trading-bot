"""Open-event-only simulated execution port."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.configuration import ExecutionAssumptions
from app.domain.models.intents import ApprovedTradeIntent
from app.domain.models.market_data import InstrumentRules
from app.domain.models.orders import Fill, SimulatedOrder
from app.domain.value_objects.identifiers import PortfolioId, RiskDecisionId
from app.domain.value_objects.time import CandleInterval


class ExecutionOutcome(StrEnum):
    """Terminal result of one deterministic execution attempt."""

    FILLED = "filled"
    REJECTED = "rejected"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """Exactly one complete fill or a reasoned rejection/failure."""

    order: SimulatedOrder
    outcome: ExecutionOutcome
    rationale_codes: tuple[str, ...]
    fill: Fill | None
    failure_code: str | None

    def __post_init__(self) -> None:
        if not self.rationale_codes:
            raise ValueError("execution result requires rationale codes")
        if self.outcome is ExecutionOutcome.FILLED:
            if self.fill is None or self.failure_code is not None:
                raise ValueError("a filled result requires one fill and no failure")
        elif self.fill is not None:
            raise ValueError("a rejected or failed result cannot contain a fill")
        if (self.outcome is ExecutionOutcome.FAILED) != (self.failure_code is not None):
            raise ValueError("only a failed result requires a failure code")


class ExecutionSimulator(Protocol):
    """Schedule approved intents and execute them only from an open event."""

    def schedule_order(
        self,
        intent: ApprovedTradeIntent,
        *,
        initial_risk_decision_id: RiskDecisionId,
        portfolio_id: PortfolioId,
        signal_close_timestamp: datetime,
        interval: CandleInterval,
        assumptions: ExecutionAssumptions,
    ) -> SimulatedOrder:
        """Create one stable pending simulated market order."""
        ...

    def execute_due_order(
        self,
        order: SimulatedOrder,
        executable_open: ExecutableOpenEvent,
        assumptions: ExecutionAssumptions,
        instrument_rules: InstrumentRules,
        final_risk_decision_id: RiskDecisionId,
    ) -> ExecutionResult:
        """Execute at a typed open boundary and produce at most one complete fill."""
        ...
