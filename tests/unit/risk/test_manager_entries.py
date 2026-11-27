"""Independent entry-risk policy, halt and immutable-decision tests."""

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.domain.models.intents import (
    EntryRiskEstimate,
    ProposedTradeIntent,
    RiskDecision,
    RiskDecisionOutcome,
    TradeSide,
)
from app.domain.models.market_data import DataQualityStatus
from app.domain.models.portfolio import PortfolioSnapshot
from app.domain.models.state import KillSwitchState, KillSwitchStatus
from app.risk.manager import RiskManager
from app.risk.rationale_codes import RiskRationaleCode
from app.risk.state import RiskState
from tests.fixtures.risk.builders import (
    DECISION_AT,
    build_entry_intent,
    build_estimate,
    build_kill_switch,
    build_portfolio,
    build_position,
    build_risk_state,
    build_rules,
)


def _assess(
    *,
    intent: ProposedTradeIntent | None = None,
    portfolio: PortfolioSnapshot | None = None,
    estimate: EntryRiskEstimate | None = None,
    risk_state: RiskState | None = None,
    kill_switch: KillSwitchState | None = None,
) -> RiskDecision:
    return RiskManager().assess(
        build_entry_intent() if intent is None else intent,
        build_portfolio() if portfolio is None else portfolio,
        build_estimate() if estimate is None else estimate,
        build_rules(),
        build_kill_switch() if kill_switch is None else kill_switch,
        build_risk_state() if risk_state is None else risk_state,
    )


def test_risk_owns_authoritative_quantity_without_mutating_strategy_proposal() -> None:
    intent = build_entry_intent()
    unchanged = replace(intent)

    decision = _assess(intent=intent)

    assert decision.outcome is RiskDecisionOutcome.APPROVED
    assert decision.approved_intent is not None
    assert decision.approved_intent.approved_quantity == Decimal("16.666")
    assert intent == unchanged
    assert not hasattr(intent, "approved_quantity")


def test_existing_position_rejects_duplicate_and_scaling_entry() -> None:
    position = build_position()
    decision = _assess(portfolio=build_portfolio(positions=(position,)))

    assert decision.outcome is RiskDecisionOutcome.REJECTED
    assert RiskRationaleCode.REJECT_EXISTING_POSITION in decision.rule_codes
    assert RiskRationaleCode.REJECT_SCALING_IN in decision.rule_codes


def test_pending_entry_rejects_duplicate_approval() -> None:
    decision = _assess(estimate=build_estimate(pending_entry_exists=True))

    assert decision.outcome is RiskDecisionOutcome.REJECTED
    assert RiskRationaleCode.REJECT_PENDING_ENTRY in decision.rule_codes


def test_non_positive_strategy_stop_is_rejected_by_manager() -> None:
    decision = _assess(
        intent=build_entry_intent(stop_distance=Decimal(0)),
        estimate=build_estimate(stop_distance=Decimal(0)),
    )

    assert decision.outcome is RiskDecisionOutcome.REJECTED
    assert RiskRationaleCode.REJECT_NON_POSITIVE_STOP in decision.rule_codes


def test_current_maximum_exposure_rejects_entry() -> None:
    decision = _assess(
        estimate=build_estimate(current_instrument_exposure=Decimal("2000"))
    )

    assert decision.outcome is RiskDecisionOutcome.REJECTED
    assert RiskRationaleCode.REJECT_MAXIMUM_EXPOSURE in decision.rule_codes


@pytest.mark.parametrize(
    ("daily_pnl", "expected_rejected"),
    [
        (Decimal("-199.999"), False),
        (Decimal("-200"), True),
        (Decimal("-200.001"), True),
    ],
)
def test_daily_loss_boundary_is_inclusive(
    daily_pnl: Decimal,
    expected_rejected: bool,
) -> None:
    decision = _assess(
        risk_state=build_risk_state(daily_realised_profit_and_loss=daily_pnl)
    )

    assert (decision.outcome is RiskDecisionOutcome.REJECTED) is expected_rejected
    assert (
        RiskRationaleCode.REJECT_DAILY_LOSS_HALT in decision.rule_codes
    ) is expected_rejected


@pytest.mark.parametrize(
    ("losses", "expected_rejected"),
    [(2, False), (3, True), (4, True)],
)
def test_three_consecutive_losing_completed_trades_halt_entries(
    losses: int,
    expected_rejected: bool,
) -> None:
    decision = _assess(
        risk_state=build_risk_state(consecutive_losing_completed_trades=losses)
    )

    assert (decision.outcome is RiskDecisionOutcome.REJECTED) is expected_rejected
    assert (
        RiskRationaleCode.REJECT_CONSECUTIVE_LOSS_HALT in decision.rule_codes
    ) is expected_rejected


def test_non_losing_completed_trade_resets_consecutive_losses() -> None:
    state = build_risk_state(consecutive_losing_completed_trades=2)

    reset = state.record_completed_trade(
        net_realised_result=Decimal(0),
        completed_at=DECISION_AT,
        current_equity=Decimal("10000"),
    )

    assert reset.consecutive_losing_completed_trades == 0
    assert _assess(risk_state=reset).outcome is RiskDecisionOutcome.APPROVED


def test_utc_day_change_resets_daily_and_consecutive_halts() -> None:
    previous_day = datetime(2023, 12, 31, 23, 59, tzinfo=UTC)
    halted = RiskState(
        portfolio_id=build_portfolio().portfolio_id,
        risk_utc_date=previous_day.date(),
        start_of_day_equity=Decimal("10000"),
        daily_realised_profit_and_loss=Decimal("-500"),
        consecutive_losing_completed_trades=3,
        as_of=previous_day,
    )

    decision = _assess(risk_state=halted)

    assert decision.outcome is RiskDecisionOutcome.APPROVED
    assert decision.start_of_day_equity == Decimal("10000")
    assert decision.daily_realised_profit_and_loss == 0
    assert decision.consecutive_losing_completed_trades == 0


def test_kill_switch_blocks_entry() -> None:
    decision = _assess(
        kill_switch=build_kill_switch(KillSwitchStatus.ACTIVE)
    )

    assert decision.outcome is RiskDecisionOutcome.REJECTED
    assert RiskRationaleCode.REJECT_KILL_SWITCH in decision.rule_codes


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (DataQualityStatus.STALE, RiskRationaleCode.REJECT_STALE_DATA),
        (DataQualityStatus.GAP, RiskRationaleCode.REJECT_INVALID_DATA),
        (DataQualityStatus.OUT_OF_ORDER, RiskRationaleCode.REJECT_INVALID_DATA),
        (DataQualityStatus.CONFLICT, RiskRationaleCode.REJECT_INVALID_DATA),
    ],
)
def test_stale_or_invalid_data_blocks_entry(
    status: DataQualityStatus,
    code: RiskRationaleCode,
) -> None:
    intent = build_entry_intent(data_quality_status=status)
    decision = _assess(
        intent=intent,
        estimate=build_estimate(data_quality_status=status),
    )

    assert decision.outcome is RiskDecisionOutcome.REJECTED
    assert code in decision.rule_codes


def test_explicit_leverage_request_is_rejected() -> None:
    decision = _assess(estimate=build_estimate(leverage_requested=True))

    assert decision.outcome is RiskDecisionOutcome.REJECTED
    assert RiskRationaleCode.REJECT_LEVERAGE in decision.rule_codes


def test_affordability_cap_prevents_implicit_leverage() -> None:
    decision = _assess(
        estimate=build_estimate(available_quote_balance=Decimal("100")),
        portfolio=build_portfolio(available_quote_balance=Decimal("100")),
    )

    assert decision.outcome is RiskDecisionOutcome.APPROVED
    assert decision.approved_intent is not None
    cost_after_fee = (
        decision.approved_intent.approved_quantity
        * decision.reference_price
        * (Decimal(1) + decision.fee_rate)
    )
    assert cost_after_fee <= Decimal("100")
    assert RiskRationaleCode.LIMIT_AVAILABLE_BALANCE in decision.rule_codes


def test_short_entry_request_is_rejected() -> None:
    intent = replace(build_entry_intent(), side=TradeSide.SELL)

    decision = _assess(intent=intent)

    assert decision.outcome is RiskDecisionOutcome.REJECTED
    assert RiskRationaleCode.REJECT_SHORT_SELLING in decision.rule_codes


def test_explicit_scaling_request_is_rejected() -> None:
    decision = _assess(estimate=build_estimate(scaling_in_requested=True))

    assert decision.outcome is RiskDecisionOutcome.REJECTED
    assert RiskRationaleCode.REJECT_SCALING_IN in decision.rule_codes


def test_deterministic_decision_identity_checksum_and_rationales() -> None:
    first = _assess()
    second = _assess()

    assert first.decision_id == second.decision_id
    assert first.decision_checksum == second.decision_checksum
    assert first.rule_codes == second.rule_codes == (
        RiskRationaleCode.APPROVE_ENTRY,
        RiskRationaleCode.LIMIT_RISK_PER_TRADE,
    )
    assert len(first.decision_checksum) == 32


def test_risk_decision_is_immutable() -> None:
    decision = _assess()

    with pytest.raises(FrozenInstanceError):
        decision.outcome = RiskDecisionOutcome.REJECTED  # type: ignore[misc]
