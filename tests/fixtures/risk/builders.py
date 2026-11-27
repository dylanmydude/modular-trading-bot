"""Deterministic exact-Decimal risk builders."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.intents import EntryRiskEstimate, ProposedTradeIntent
from app.domain.models.market_data import (
    BTC_USDT,
    DataQualityStatus,
    InstrumentRules,
)
from app.domain.models.portfolio import Balance, PortfolioSnapshot, Position
from app.domain.models.state import KillSwitchState, KillSwitchStatus
from app.domain.value_objects.identifiers import InstrumentRuleVersionId
from app.domain.value_objects.time import CandleInterval
from app.risk.state import RiskState
from app.strategies.vwap_momentum import VwapMomentumStrategy
from tests.fixtures.strategy.builders import (
    PORTFOLIO_ID,
    build_context,
    build_position,
)

DECISION_AT = datetime(2024, 1, 1, 12, 15, tzinfo=UTC)
RULE_VERSION_ID = InstrumentRuleVersionId.from_string(
    "60000000-0000-4000-8000-000000000001"
)


def build_rules(
    *,
    minimum_quantity: Decimal = Decimal("0.001"),
    quantity_step: Decimal = Decimal("0.001"),
    minimum_notional: Decimal = Decimal("10"),
) -> InstrumentRules:
    """Build fixed BTC/USDT public quantity and notional filters."""
    return InstrumentRules(
        version_id=RULE_VERSION_ID,
        instrument=BTC_USDT,
        minimum_quantity=minimum_quantity,
        quantity_step=quantity_step,
        price_tick=Decimal("0.01"),
        minimum_notional=minimum_notional,
        effective_from=datetime(2023, 1, 1, tzinfo=UTC),
        observed_at=datetime(2023, 1, 1, tzinfo=UTC),
    )


def build_entry_intent(
    *,
    stop_distance: Decimal = Decimal("3"),
    data_quality_status: DataQualityStatus = DataQualityStatus.FRESH_CONTINUOUS,
) -> ProposedTradeIntent:
    """Build a valid strategy proposal and vary only risk-owned inputs."""
    evaluation = VwapMomentumStrategy().evaluate(build_context())
    intent = evaluation.proposed_intents[0]
    return replace(
        intent,
        proposed_stop_distance=stop_distance,
        data_quality_status=data_quality_status,
    )


def build_exit_intent(position: Position | None = None) -> ProposedTradeIntent:
    """Build an ordinary full long-exit proposal."""
    actual_position = build_position() if position is None else position
    evaluation = VwapMomentumStrategy().evaluate(
        build_context(
            position=actual_position,
            low=actual_position.fixed_stop_price,
            high=max(Decimal("108"), actual_position.average_entry_price),
        )
    )
    return evaluation.proposed_intents[0]


def build_portfolio(
    *,
    equity: Decimal = Decimal("10000"),
    available_quote_balance: Decimal = Decimal("10000"),
    positions: tuple[Position, ...] = (),
    observed_at: datetime = DECISION_AT,
) -> PortfolioSnapshot:
    """Build one exact read-only portfolio risk snapshot."""
    return PortfolioSnapshot(
        portfolio_id=PORTFOLIO_ID,
        balances=(
            Balance(
                asset="USDT",
                available=available_quote_balance,
                reserved=Decimal(0),
            ),
        ),
        positions=positions,
        equity=equity,
        realised_profit_and_loss=Decimal(0),
        unrealised_profit_and_loss=Decimal(0),
        observed_at=observed_at,
    )


def build_estimate(
    *,
    equity: Decimal = Decimal("10000"),
    available_quote_balance: Decimal = Decimal("10000"),
    stop_distance: Decimal = Decimal("3"),
    price: Decimal = Decimal("100"),
    fee_rate: Decimal = Decimal("0.001"),
    current_instrument_exposure: Decimal = Decimal(0),
    pending_entry_exists: bool = False,
    data_quality_status: DataQualityStatus = DataQualityStatus.FRESH_CONTINUOUS,
    leverage_requested: bool = False,
    short_selling_requested: bool = False,
    scaling_in_requested: bool = False,
) -> EntryRiskEstimate:
    """Build exact initial entry facts."""
    return EntryRiskEstimate(
        current_equity=equity,
        available_quote_balance=available_quote_balance,
        stop_distance=stop_distance,
        estimated_buy_fill_price=price,
        fee_rate=fee_rate,
        current_instrument_exposure=current_instrument_exposure,
        pending_entry_exists=pending_entry_exists,
        data_quality_status=data_quality_status,
        leverage_requested=leverage_requested,
        short_selling_requested=short_selling_requested,
        scaling_in_requested=scaling_in_requested,
    )


def build_risk_state(
    *,
    start_of_day_equity: Decimal = Decimal("10000"),
    daily_realised_profit_and_loss: Decimal = Decimal(0),
    consecutive_losing_completed_trades: int = 0,
    as_of: datetime = DECISION_AT,
) -> RiskState:
    """Build one immutable daily risk-state projection."""
    return RiskState(
        portfolio_id=PORTFOLIO_ID,
        risk_utc_date=as_of.date(),
        start_of_day_equity=start_of_day_equity,
        daily_realised_profit_and_loss=daily_realised_profit_and_loss,
        consecutive_losing_completed_trades=consecutive_losing_completed_trades,
        as_of=as_of,
    )


def build_kill_switch(
    status: KillSwitchStatus = KillSwitchStatus.INACTIVE,
) -> KillSwitchState:
    """Build durable kill-switch state for the fixture portfolio."""
    return KillSwitchState(
        portfolio_id=PORTFOLIO_ID,
        status=status,
        reason="test activation" if status is KillSwitchStatus.ACTIVE else None,
        changed_at=DECISION_AT,
    )


def build_executable_open(
    *,
    price: Decimal = Decimal("100"),
    opening_timestamp: datetime = DECISION_AT,
    observation_timestamp: datetime = DECISION_AT,
) -> ExecutableOpenEvent:
    """Build an open-only event containing no future OHLCV fields."""
    return ExecutableOpenEvent(
        instrument=BTC_USDT,
        interval=CandleInterval.FIFTEEN_MINUTES,
        opening_timestamp=opening_timestamp,
        executable_reference_open_price=price,
        source_identity=f"risk-open:{opening_timestamp.isoformat()}",
        observation_timestamp=observation_timestamp,
    )


__all__ = [
    "DECISION_AT",
    "build_entry_intent",
    "build_estimate",
    "build_executable_open",
    "build_exit_intent",
    "build_kill_switch",
    "build_portfolio",
    "build_position",
    "build_risk_state",
    "build_rules",
]
