"""Exact ordinary-exit disjunction and precedence tests."""

from dataclasses import replace
from decimal import Decimal

import pytest

from app.domain.models.intents import (
    IntentOrigin,
    IntentType,
    RationaleCode,
    StrategyEvaluationOutcome,
    TradeSide,
)
from app.domain.models.state import KillSwitchStatus
from app.strategies.rationale_codes import EXIT_RATIONALE_PRECEDENCE
from app.strategies.vwap_momentum import VwapMomentumStrategy
from tests.fixtures.strategy.builders import build_context, build_position


@pytest.mark.parametrize(
    ("close", "proposed"),
    [
        (Decimal("104.999"), True),
        (Decimal("105"), False),
        (Decimal("105.001"), False),
    ],
)
def test_close_below_vwap_is_strict(close: Decimal, proposed: bool) -> None:
    result = VwapMomentumStrategy().evaluate(
        build_context(close=close, position=build_position())
    )

    assert (RationaleCode.EXIT_CLOSE_BELOW_VWAP in result.rationale_codes) is proposed


@pytest.mark.parametrize(
    ("previous_fast", "previous_slow", "current_fast", "current_slow", "proposed"),
    [
        (Decimal("105"), Decimal("104.8"), Decimal("104.5"), Decimal("104.7"), True),
        (Decimal("104.8"), Decimal("104.8"), Decimal("104.5"), Decimal("104.7"), True),
        (Decimal("104.7"), Decimal("104.8"), Decimal("104.5"), Decimal("104.7"), False),
        (Decimal("105"), Decimal("104.8"), Decimal("104.7"), Decimal("104.7"), False),
        (Decimal("105"), Decimal("104.8"), Decimal("104.701"), Decimal("104.7"), False),
    ],
)
def test_ema_bearish_cross_boundaries(
    previous_fast: Decimal,
    previous_slow: Decimal,
    current_fast: Decimal,
    current_slow: Decimal,
    proposed: bool,
) -> None:
    result = VwapMomentumStrategy().evaluate(
        build_context(
            position=build_position(),
            previous_ema_9=previous_fast,
            previous_ema_21=previous_slow,
            ema_9=current_fast,
            ema_21=current_slow,
        )
    )

    assert (RationaleCode.EXIT_EMA_BEARISH_CROSS in result.rationale_codes) is proposed


@pytest.mark.parametrize(
    ("low", "proposed"),
    [
        (Decimal("97.001"), False),
        (Decimal("97"), True),
        (Decimal("96.999"), True),
    ],
)
def test_stop_boundary_is_inclusive(low: Decimal, proposed: bool) -> None:
    result = VwapMomentumStrategy().evaluate(
        build_context(low=low, position=build_position())
    )

    assert (RationaleCode.EXIT_STOP_TRIGGERED in result.rationale_codes) is proposed


@pytest.mark.parametrize(
    ("high", "proposed"),
    [
        (Decimal("109.999"), False),
        (Decimal("110"), True),
        (Decimal("110.001"), True),
    ],
)
def test_target_boundary_is_inclusive(high: Decimal, proposed: bool) -> None:
    result = VwapMomentumStrategy().evaluate(
        build_context(high=high, position=build_position())
    )

    assert (RationaleCode.EXIT_TARGET_TRIGGERED in result.rationale_codes) is proposed


def test_stop_and_target_same_candle_produce_one_stop_first_exit() -> None:
    result = VwapMomentumStrategy().evaluate(
        build_context(low=Decimal("96"), high=Decimal("111"), position=build_position())
    )

    assert result.outcome is StrategyEvaluationOutcome.EXIT_PROPOSED
    assert len(result.proposed_intents) == 1
    assert result.rationale_codes == (
        RationaleCode.EXIT_STOP_TRIGGERED,
        RationaleCode.EXIT_TARGET_TRIGGERED,
    )
    intent = result.proposed_intents[0]
    assert intent.side is TradeSide.SELL
    assert intent.intent_type is IntentType.EXIT_LONG


def test_all_simultaneous_exit_reasons_have_stable_primary_order() -> None:
    result = VwapMomentumStrategy().evaluate(
        build_context(
            close=Decimal("104"),
            low=Decimal("96"),
            high=Decimal("111"),
            previous_ema_9=Decimal("105"),
            previous_ema_21=Decimal("104.8"),
            ema_9=Decimal("104.5"),
            ema_21=Decimal("104.7"),
            position=build_position(completed_holding_candles=16),
        )
    )

    assert result.rationale_codes == (
        RationaleCode.EXIT_STOP_TRIGGERED,
        RationaleCode.EXIT_TARGET_TRIGGERED,
        RationaleCode.EXIT_CLOSE_BELOW_VWAP,
        RationaleCode.EXIT_EMA_BEARISH_CROSS,
        RationaleCode.EXIT_MAX_HOLDING_PERIOD,
    )
    assert len(result.proposed_intents) == 1


def test_holding_candle_15_does_not_exit_and_candle_16_does() -> None:
    candle_15 = VwapMomentumStrategy().evaluate(
        build_context(position=build_position(completed_holding_candles=15))
    )
    candle_16 = VwapMomentumStrategy().evaluate(
        build_context(position=build_position(completed_holding_candles=16))
    )

    assert RationaleCode.EXIT_MAX_HOLDING_PERIOD not in candle_15.rationale_codes
    assert candle_15.outcome is StrategyEvaluationOutcome.NO_SIGNAL
    assert candle_16.rationale_codes == (RationaleCode.EXIT_MAX_HOLDING_PERIOD,)
    assert candle_16.outcome is StrategyEvaluationOutcome.EXIT_PROPOSED


def test_pending_exit_suppresses_duplicate_proposal() -> None:
    result = VwapMomentumStrategy().evaluate(
        build_context(
            low=Decimal("96"),
            position=build_position(),
            pending_exit=True,
        )
    )

    assert not result.proposed_intents
    assert result.rationale_codes == (RationaleCode.NO_SIGNAL_EXIT_PENDING,)


def test_missing_ema_only_disables_cross_detection() -> None:
    no_exit = VwapMomentumStrategy().evaluate(
        build_context(
            previous_ema_21=None,
            position=build_position(),
            indicator_ready=False,
        )
    )
    stop_exit = VwapMomentumStrategy().evaluate(
        build_context(
            previous_ema_21=None,
            low=Decimal("97"),
            position=build_position(),
            indicator_ready=False,
        )
    )

    assert RationaleCode.NO_SIGNAL_WARMUP in no_exit.rationale_codes
    assert RationaleCode.NO_SIGNAL_TREND in no_exit.rationale_codes
    assert RationaleCode.NO_SIGNAL_NO_EXIT_CONDITION in no_exit.rationale_codes
    assert stop_exit.rationale_codes == (RationaleCode.EXIT_STOP_TRIGGERED,)


def test_undefined_vwap_stale_data_and_kill_switch_do_not_suppress_stop() -> None:
    result = VwapMomentumStrategy().evaluate(
        build_context(
            daily_vwap=None,
            indicator_ready=False,
            fresh=False,
            low=Decimal("97"),
            position=build_position(),
            kill_switch_status=KillSwitchStatus.ACTIVE,
        )
    )

    assert result.rationale_codes == (RationaleCode.EXIT_STOP_TRIGGERED,)


def test_risk_mandated_exit_is_representable_but_not_strategy_owned() -> None:
    assert EXIT_RATIONALE_PRECEDENCE[0] is RationaleCode.EXIT_RISK_MANDATED
    assert IntentOrigin.RISK_MANAGER.value == "risk_manager"

    result = VwapMomentumStrategy().evaluate(
        build_context(low=Decimal("97"), position=build_position())
    )
    assert RationaleCode.EXIT_RISK_MANDATED not in result.rationale_codes

    risk_owned = replace(
        result.proposed_intents[0],
        origin=IntentOrigin.RISK_MANAGER,
        rationale_codes=(RationaleCode.EXIT_RISK_MANDATED,),
    )
    assert risk_owned.origin is IntentOrigin.RISK_MANAGER
    assert risk_owned.rationale_codes == (RationaleCode.EXIT_RISK_MANDATED,)
