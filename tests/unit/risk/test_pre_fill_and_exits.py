"""Due-open risk recheck and risk-reducing exit boundaries."""

from dataclasses import replace
from decimal import Decimal
from typing import cast

import pytest

from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.intents import (
    IntentOrigin,
    RationaleCode,
    RiskDecision,
    RiskDecisionOutcome,
    RiskDecisionPhase,
)
from app.domain.models.market_data import DataQualityStatus
from app.domain.models.state import KillSwitchStatus
from app.risk.manager import RiskManager
from app.risk.rationale_codes import RiskRationaleCode
from app.risk.state import RiskState
from tests.fixtures.risk.builders import (
    build_entry_intent,
    build_estimate,
    build_executable_open,
    build_exit_intent,
    build_kill_switch,
    build_portfolio,
    build_position,
    build_risk_state,
    build_rules,
)
from tests.fixtures.strategy.builders import build_context


def _notional_limited_initial() -> tuple[RiskManager, RiskDecision, RiskState]:
    manager = RiskManager()
    intent = build_entry_intent(stop_distance=Decimal("1"))
    portfolio = build_portfolio()
    state = build_risk_state()
    decision = manager.assess(
        intent,
        portfolio,
        build_estimate(stop_distance=Decimal("1"), price=Decimal("1000")),
        build_rules(),
        build_kill_switch(),
        state,
    )
    assert decision.approved_intent is not None
    assert decision.approved_intent.approved_quantity == Decimal("2.000")
    return manager, decision, state


def test_pre_fill_recheck_uses_actual_executable_reference_price() -> None:
    manager, initial, state = _notional_limited_initial()
    event = build_executable_open(price=Decimal("2000"))

    final = manager.recheck_entry(
        initial,
        event,
        build_portfolio(),
        build_rules(),
        build_kill_switch(),
        state,
    )

    assert final.phase is RiskDecisionPhase.PRE_FILL
    assert final.outcome is RiskDecisionOutcome.RESIZED
    assert final.reference_price == event.executable_reference_open_price
    assert final.approved_intent is not None
    assert final.approved_intent.approved_quantity == Decimal("1.000")
    assert RiskRationaleCode.RESIZE_ENTRY in final.rule_codes


def test_pre_fill_recheck_rejects_a_completed_candle_event() -> None:
    manager, initial, state = _notional_limited_initial()
    wrong_event = cast(ExecutableOpenEvent, build_context().candle_event)

    with pytest.raises(TypeError, match="ExecutableOpenEvent required"):
        manager.recheck_entry(
            initial,
            wrong_event,
            build_portfolio(),
            build_rules(),
            build_kill_switch(),
            state,
        )


def test_pre_fill_recheck_resizes_for_changed_portfolio_equity() -> None:
    manager, initial, state = _notional_limited_initial()
    smaller_portfolio = build_portfolio(
        equity=Decimal("5000"),
        available_quote_balance=Decimal("5000"),
    )

    final = manager.recheck_entry(
        initial,
        build_executable_open(price=Decimal("1000")),
        smaller_portfolio,
        build_rules(),
        build_kill_switch(),
        state,
    )

    assert final.outcome is RiskDecisionOutcome.RESIZED
    assert final.approved_intent is not None
    assert final.approved_intent.approved_quantity == Decimal("1.000")


def test_pre_fill_recheck_never_increases_initial_approval() -> None:
    manager, initial, state = _notional_limited_initial()

    final = manager.recheck_entry(
        initial,
        build_executable_open(price=Decimal("500")),
        build_portfolio(),
        build_rules(),
        build_kill_switch(),
        state,
    )

    assert final.outcome is RiskDecisionOutcome.APPROVED
    assert final.approved_intent is not None
    assert final.approved_intent.approved_quantity == Decimal("2.000")
    assert RiskRationaleCode.LIMIT_INITIAL_APPROVAL in final.rule_codes


def test_pre_fill_recheck_rejects_changed_insufficient_balance() -> None:
    manager, initial, state = _notional_limited_initial()

    final = manager.recheck_entry(
        initial,
        build_executable_open(price=Decimal("1000")),
        build_portfolio(available_quote_balance=Decimal(0)),
        build_rules(),
        build_kill_switch(),
        state,
    )

    assert final.outcome is RiskDecisionOutcome.REJECTED
    assert final.approved_intent is None
    assert RiskRationaleCode.REJECT_INSUFFICIENT_BALANCE in final.rule_codes


def test_pre_fill_recheck_rejects_position_opened_since_initial_approval() -> None:
    manager, initial, state = _notional_limited_initial()

    final = manager.recheck_entry(
        initial,
        build_executable_open(price=Decimal("1000")),
        build_portfolio(positions=(build_position(),)),
        build_rules(),
        build_kill_switch(),
        state,
    )

    assert final.outcome is RiskDecisionOutcome.REJECTED
    assert RiskRationaleCode.REJECT_EXISTING_POSITION in final.rule_codes
    assert RiskRationaleCode.REJECT_SCALING_IN in final.rule_codes


def test_pre_fill_recheck_rejects_new_kill_switch_or_invalid_data() -> None:
    manager, initial, state = _notional_limited_initial()

    killed = manager.recheck_entry(
        initial,
        build_executable_open(price=Decimal("1000")),
        build_portfolio(),
        build_rules(),
        build_kill_switch(KillSwitchStatus.ACTIVE),
        state,
    )
    invalid = manager.recheck_entry(
        initial,
        build_executable_open(price=Decimal("1000")),
        build_portfolio(),
        build_rules(),
        build_kill_switch(),
        state,
        data_quality_status=DataQualityStatus.GAP,
    )

    assert RiskRationaleCode.REJECT_KILL_SWITCH in killed.rule_codes
    assert RiskRationaleCode.REJECT_INVALID_DATA in invalid.rule_codes


def test_pre_fill_decision_identity_changes_with_actual_price() -> None:
    manager, initial, state = _notional_limited_initial()

    first = manager.recheck_entry(
        initial,
        build_executable_open(price=Decimal("1000")),
        build_portfolio(),
        build_rules(),
        build_kill_switch(),
        state,
    )
    repeated = manager.recheck_entry(
        initial,
        build_executable_open(price=Decimal("1000")),
        build_portfolio(),
        build_rules(),
        build_kill_switch(),
        state,
    )
    changed = manager.recheck_entry(
        initial,
        build_executable_open(price=Decimal("2000")),
        build_portfolio(),
        build_rules(),
        build_kill_switch(),
        state,
    )

    assert first.decision_id == repeated.decision_id
    assert first.rule_codes == repeated.rule_codes
    assert changed.decision_id != first.decision_id


def test_daily_and_consecutive_entry_halts_do_not_block_ordinary_exit() -> None:
    manager = RiskManager()
    position = build_position()
    halted = build_risk_state(
        daily_realised_profit_and_loss=Decimal("-200"),
        consecutive_losing_completed_trades=3,
    )

    decision = manager.assess_exit(
        build_exit_intent(position),
        build_portfolio(positions=(position,)),
        Decimal("100"),
        build_rules(),
        build_kill_switch(),
        halted,
    )

    assert decision.outcome is RiskDecisionOutcome.APPROVED
    assert decision.approved_intent is not None
    assert decision.approved_intent.approved_quantity == position.quantity
    assert RiskRationaleCode.ALLOW_EXIT_WHILE_ENTRY_HALTED in decision.rule_codes


def test_kill_switch_allows_controlled_risk_reducing_exit() -> None:
    manager = RiskManager()
    position = build_position()

    decision = manager.assess_exit(
        build_exit_intent(position),
        build_portfolio(positions=(position,)),
        Decimal("100"),
        build_rules(),
        build_kill_switch(KillSwitchStatus.ACTIVE),
        build_risk_state(),
    )

    assert decision.outcome is RiskDecisionOutcome.APPROVED
    assert RiskRationaleCode.ALLOW_EXIT_KILL_SWITCH in decision.rule_codes


def test_risk_manager_creates_risk_mandated_exit_without_strategy_signal() -> None:
    manager = RiskManager()
    position = build_position()
    context = build_context(
        position=position,
        data_status=DataQualityStatus.STALE,
        fresh=False,
    )
    portfolio = build_portfolio(positions=(position,))

    result = manager.mandate_exit(
        context,
        portfolio,
        Decimal("100"),
        build_rules(),
        build_kill_switch(KillSwitchStatus.ACTIVE),
        build_risk_state(),
    )

    assert result.intent.origin is IntentOrigin.RISK_MANAGER
    assert result.intent.rationale_codes == (RationaleCode.EXIT_RISK_MANDATED,)
    assert result.intent.data_quality_status is DataQualityStatus.STALE
    assert result.decision.outcome is RiskDecisionOutcome.EXIT_REQUIRED
    assert result.decision.phase is RiskDecisionPhase.MANDATED_EXIT
    assert result.decision.approved_intent is not None
    assert result.decision.approved_intent.approved_quantity == position.quantity
    assert RiskRationaleCode.EXIT_MANDATED in result.decision.rule_codes


def test_exit_rejects_quantity_that_is_not_consistent_with_quantity_step() -> None:
    manager = RiskManager()
    position = replace(build_position(), quantity=Decimal("0.1005"))

    decision = manager.assess_exit(
        build_exit_intent(position),
        build_portfolio(positions=(position,)),
        Decimal("100"),
        build_rules(quantity_step=Decimal("0.001")),
        build_kill_switch(),
        build_risk_state(),
    )

    assert decision.outcome is RiskDecisionOutcome.REJECTED
    assert RiskRationaleCode.REJECT_INVALID_POSITION_QUANTITY in decision.rule_codes
