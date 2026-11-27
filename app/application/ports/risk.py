"""Independent risk-manager port."""

from datetime import datetime
from decimal import Decimal
from typing import Protocol

from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.intents import EntryRiskEstimate, ProposedTradeIntent, RiskDecision
from app.domain.models.market_data import DataQualityStatus, InstrumentRules
from app.domain.models.portfolio import PortfolioSnapshot
from app.domain.models.state import KillSwitchState
from app.risk.state import RiskState


class RiskManager(Protocol):
    """Approve, reject or resize proposals independently of strategy code."""

    def assess(
        self,
        intent: ProposedTradeIntent,
        portfolio: PortfolioSnapshot,
        estimate: EntryRiskEstimate,
        instrument_rules: InstrumentRules,
        kill_switch: KillSwitchState,
        risk_state: RiskState | None = None,
    ) -> RiskDecision:
        """Assess a proposal using current portfolio and durable risk state."""
        ...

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
        """Recheck a due entry against its typed executable-open observation."""
        ...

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
        """Assess a controlled full risk-reducing exit."""
        ...
