"""Exact VWAP momentum entry-conjunction tests."""

from dataclasses import fields
from decimal import Decimal
from typing import Any, cast

import pytest

from app.domain.models.intents import (
    IntentType,
    ProposedTradeIntent,
    RationaleCode,
    StrategyEvaluationOutcome,
    TradeSide,
)
from app.domain.models.state import KillSwitchStatus
from app.strategies.vwap_momentum import VwapMomentumStrategy
from tests.fixtures.strategy.builders import build_context, build_position


def test_every_entry_gate_passes_before_one_buy_proposal() -> None:
    result = VwapMomentumStrategy().evaluate(build_context())

    assert result.outcome is StrategyEvaluationOutcome.ENTRY_PROPOSED
    assert result.rationale_codes == (RationaleCode.ENTRY_VWAP_MOMENTUM_CONFIRMED,)
    assert len(result.proposed_intents) == 1
    intent = result.proposed_intents[0]
    assert intent.side is TradeSide.BUY
    assert intent.intent_type is IntentType.ENTRY_LONG
    assert intent.proposed_stop_distance == Decimal("3.0")
    assert intent.proposed_maximum_holding_candles == 16
    assert all(gate.status.value == "passed" for gate in result.gate_outcomes)
    assert "quantity" not in {field.name for field in fields(ProposedTradeIntent)}
    assert "approved_quantity" not in {field.name for field in fields(ProposedTradeIntent)}


@pytest.mark.parametrize(
    ("overrides", "proposed", "expected_code"),
    [
        ({"close": Decimal("104.999")}, False, RationaleCode.NO_SIGNAL_CLOSE_NOT_ABOVE_VWAP),
        ({"close": Decimal("105")}, False, RationaleCode.NO_SIGNAL_CLOSE_NOT_ABOVE_VWAP),
        ({"close": Decimal("105.001")}, True, None),
        (
            {"ema_9": Decimal("104.799"), "previous_ema_9": Decimal("104")},
            False,
            RationaleCode.NO_SIGNAL_TREND,
        ),
        (
            {"ema_9": Decimal("104.8"), "previous_ema_9": Decimal("104")},
            False,
            RationaleCode.NO_SIGNAL_TREND,
        ),
        (
            {"ema_9": Decimal("104.801"), "previous_ema_9": Decimal("104")},
            True,
            None,
        ),
        (
            {"ema_9": Decimal("105.499"), "previous_ema_9": Decimal("105.5")},
            False,
            RationaleCode.NO_SIGNAL_TREND,
        ),
        (
            {"ema_9": Decimal("105.5"), "previous_ema_9": Decimal("105.5")},
            False,
            RationaleCode.NO_SIGNAL_TREND,
        ),
        (
            {"ema_9": Decimal("105.501"), "previous_ema_9": Decimal("105.5")},
            True,
            None,
        ),
        ({"volume": Decimal("149.999")}, False, RationaleCode.NO_SIGNAL_VOLUME),
        ({"volume": Decimal("150")}, True, None),
        ({"volume": Decimal("150.001")}, True, None),
    ],
)
def test_entry_boolean_boundaries(
    overrides: dict[str, object],
    proposed: bool,
    expected_code: RationaleCode | None,
) -> None:
    result = VwapMomentumStrategy().evaluate(build_context(**cast(Any, overrides)))

    assert bool(result.proposed_intents) is proposed
    if expected_code is not None:
        assert expected_code in result.rationale_codes


def test_volume_gate_uses_supplied_previous_average_and_excludes_current() -> None:
    result = VwapMomentumStrategy().evaluate(build_context(volume=Decimal("1000")))
    volume_gate = next(
        gate for gate in result.gate_outcomes if gate.gate == "volume_at_or_above_threshold"
    )

    assert result.outcome is StrategyEvaluationOutcome.ENTRY_PROPOSED
    assert dict(volume_gate.operands) == {
        "current_volume": Decimal("1000"),
        "previous_average": Decimal("100"),
        "multiplier": Decimal("1.5"),
        "threshold": Decimal("150.0"),
    }


def test_zero_volume_obeys_only_the_inclusive_threshold_rule() -> None:
    positive_average = VwapMomentumStrategy().evaluate(
        build_context(volume=Decimal("0"))
    )
    zero_average = VwapMomentumStrategy().evaluate(
        build_context(
            volume=Decimal("0"),
            previous_volume_average_20=Decimal("0"),
        )
    )

    assert positive_average.rationale_codes == (RationaleCode.NO_SIGNAL_VOLUME,)
    assert zero_average.outcome is StrategyEvaluationOutcome.ENTRY_PROPOSED


@pytest.mark.parametrize(
    ("overrides", "extra_code"),
    [
        ({"ema_21": None, "indicator_ready": False}, RationaleCode.NO_SIGNAL_TREND),
        ({"previous_ema_9": None, "indicator_ready": False}, RationaleCode.NO_SIGNAL_TREND),
        ({"previous_volume_average_20": None, "indicator_ready": False}, None),
        ({"atr_14": None, "indicator_ready": False}, None),
    ],
)
def test_missing_required_inputs_are_warmup_no_signal(
    overrides: dict[str, object],
    extra_code: RationaleCode | None,
) -> None:
    result = VwapMomentumStrategy().evaluate(build_context(**cast(Any, overrides)))

    assert result.outcome is StrategyEvaluationOutcome.NO_SIGNAL
    assert RationaleCode.NO_SIGNAL_WARMUP in result.rationale_codes
    if extra_code is not None:
        assert extra_code in result.rationale_codes


def test_undefined_vwap_is_not_substituted() -> None:
    result = VwapMomentumStrategy().evaluate(
        build_context(daily_vwap=None, indicator_ready=False)
    )

    assert not result.proposed_intents
    assert RationaleCode.NO_SIGNAL_VWAP_UNDEFINED in result.rationale_codes
    gate = next(gate for gate in result.gate_outcomes if gate.gate == "vwap_defined")
    assert gate.status.value == "failed"


def test_position_pending_entry_and_kill_switch_each_block_entry() -> None:
    position = VwapMomentumStrategy().evaluate(build_context(position=build_position()))
    pending = VwapMomentumStrategy().evaluate(build_context(pending_entry=True))
    killed = VwapMomentumStrategy().evaluate(
        build_context(kill_switch_status=KillSwitchStatus.ACTIVE)
    )

    assert not position.proposed_intents
    assert RationaleCode.NO_SIGNAL_POSITION_EXISTS in position.rationale_codes
    assert pending.rationale_codes[0] is RationaleCode.NO_SIGNAL_PENDING_ENTRY
    assert killed.rationale_codes[0] is RationaleCode.NO_SIGNAL_KILL_SWITCH


def test_zero_atr_remains_a_proposal_for_downstream_risk_rejection() -> None:
    result = VwapMomentumStrategy().evaluate(build_context(atr_14=Decimal("0")))

    assert result.outcome is StrategyEvaluationOutcome.ENTRY_PROPOSED
    assert result.proposed_intents[0].proposed_stop_distance == Decimal("0.0")
