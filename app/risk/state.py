"""Immutable portfolio-wide daily and consecutive-loss risk state."""

from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal

from app.domain.models.configuration import RiskLimits
from app.domain.models.intents import ProposedTradeIntent, RiskDecision
from app.domain.value_objects.identifiers import PortfolioId
from app.domain.value_objects.money import ensure_decimal, ensure_non_negative_decimal
from app.domain.value_objects.time import ensure_utc
from app.risk.limits import DEFAULT_RISK_LIMITS, maximum_daily_realised_loss


@dataclass(frozen=True, slots=True)
class RiskState:
    """One portfolio's exact risk counters for a single UTC accounting day."""

    portfolio_id: PortfolioId
    risk_utc_date: date
    start_of_day_equity: Decimal
    daily_realised_profit_and_loss: Decimal
    consecutive_losing_completed_trades: int
    as_of: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.portfolio_id, PortfolioId):
            raise TypeError("portfolio_id must be a PortfolioId")
        if not isinstance(self.risk_utc_date, date):
            raise TypeError("risk UTC date must be a date")
        ensure_non_negative_decimal(self.start_of_day_equity, "start-of-day equity")
        ensure_decimal(
            self.daily_realised_profit_and_loss,
            "daily realised profit and loss",
        )
        if (
            not isinstance(self.consecutive_losing_completed_trades, int)
            or isinstance(self.consecutive_losing_completed_trades, bool)
            or self.consecutive_losing_completed_trades < 0
        ):
            raise ValueError("consecutive losing completed trades must be non-negative")
        ensure_utc(self.as_of, "risk state timestamp")
        if self.as_of.date() != self.risk_utc_date:
            raise ValueError("risk state timestamp must belong to its UTC date")

    @classmethod
    def start(
        cls,
        *,
        portfolio_id: PortfolioId,
        current_equity: Decimal,
        started_at: datetime,
    ) -> "RiskState":
        """Create the immutable baseline for a portfolio's first UTC day."""
        ensure_utc(started_at, "risk state start timestamp")
        return cls(
            portfolio_id=portfolio_id,
            risk_utc_date=started_at.date(),
            start_of_day_equity=ensure_non_negative_decimal(
                current_equity,
                "current equity",
            ),
            daily_realised_profit_and_loss=Decimal(0),
            consecutive_losing_completed_trades=0,
            as_of=started_at,
        )

    @property
    def daily_realised_loss(self) -> Decimal:
        """Return the non-negative loss implied by signed daily net P&L."""
        return max(Decimal(0), -self.daily_realised_profit_and_loss)

    def at_boundary(
        self,
        *,
        boundary_at: datetime,
        current_equity: Decimal,
    ) -> "RiskState":
        """Advance monotonically and reset both counters on a new UTC day."""
        ensure_utc(boundary_at, "risk boundary timestamp")
        checked_equity = ensure_non_negative_decimal(current_equity, "current equity")
        if boundary_at < self.as_of:
            raise ValueError("risk state cannot move backwards")
        if boundary_at.date() == self.risk_utc_date:
            return replace(self, as_of=boundary_at)
        return RiskState(
            portfolio_id=self.portfolio_id,
            risk_utc_date=boundary_at.date(),
            start_of_day_equity=checked_equity,
            daily_realised_profit_and_loss=Decimal(0),
            consecutive_losing_completed_trades=0,
            as_of=boundary_at,
        )

    def record_completed_trade(
        self,
        *,
        net_realised_result: Decimal,
        completed_at: datetime,
        current_equity: Decimal,
    ) -> "RiskState":
        """Record one fully closed net result with the exact reset semantics."""
        checked_result = ensure_decimal(net_realised_result, "net realised result")
        state = self.at_boundary(
            boundary_at=completed_at,
            current_equity=current_equity,
        )
        consecutive_losses = (
            state.consecutive_losing_completed_trades + 1
            if checked_result < 0
            else 0
        )
        return replace(
            state,
            daily_realised_profit_and_loss=(
                state.daily_realised_profit_and_loss + checked_result
            ),
            consecutive_losing_completed_trades=consecutive_losses,
        )

    def daily_loss_halted(self, limits: RiskLimits = DEFAULT_RISK_LIMITS) -> bool:
        """Return true at or beyond the exact configured daily-loss boundary."""
        return self.daily_realised_loss >= maximum_daily_realised_loss(
            self.start_of_day_equity,
            limits,
        )

    def consecutive_loss_halted(
        self,
        limits: RiskLimits = DEFAULT_RISK_LIMITS,
    ) -> bool:
        """Return true at or beyond the configured losing-trade count."""
        return self.consecutive_losing_completed_trades >= limits.consecutive_loss_limit


@dataclass(frozen=True, slots=True)
class RiskMandatedExit:
    """Risk-owned exit proposal paired with its immutable approval decision."""

    intent: ProposedTradeIntent
    decision: RiskDecision

    def __post_init__(self) -> None:
        if self.intent.intent_id != self.decision.proposed_intent_id:
            raise ValueError("risk-mandated intent and decision identities must agree")


__all__ = ["RiskMandatedExit", "RiskState"]
