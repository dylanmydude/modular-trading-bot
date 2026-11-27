"""Decision explanations, input safety and deterministic identity tests."""

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.intents import (
    GateStatus,
    RationaleCode,
    StrategyEvaluationOutcome,
)
from app.domain.models.market_data import BTC_USDT, CandleValidationStatus, DataQualityStatus
from app.domain.value_objects.time import CandleInterval
from app.strategies.vwap_momentum import VwapMomentumStrategy
from tests.fixtures.strategy.builders import (
    DEFAULT_OPEN_TIMESTAMP,
    build_context,
    build_position,
)


@pytest.mark.parametrize(
    ("overrides", "expected_code"),
    [
        (
            {"fresh": False, "data_status": DataQualityStatus.STALE},
            RationaleCode.NO_SIGNAL_DATA_STALE,
        ),
        (
            {
                "continuous": False,
                "indicator_continuous": False,
                "data_status": DataQualityStatus.GAP,
            },
            RationaleCode.NO_SIGNAL_DATA_GAP,
        ),
        (
            {"chronological": False, "data_status": DataQualityStatus.OUT_OF_ORDER},
            RationaleCode.NO_SIGNAL_DATA_OUT_OF_ORDER,
        ),
        (
            {
                "current_session_complete": False,
                "warmed_up": False,
                "indicator_ready": False,
                "data_status": DataQualityStatus.WARMING_UP,
            },
            RationaleCode.NO_SIGNAL_WARMUP,
        ),
    ],
)
def test_stale_gapped_out_of_order_and_warmup_data_fail_closed(
    overrides: dict[str, object],
    expected_code: RationaleCode,
) -> None:
    result = VwapMomentumStrategy().evaluate(build_context(**cast(Any, overrides)))

    assert result.outcome is StrategyEvaluationOutcome.NO_SIGNAL
    assert not result.proposed_intents
    assert expected_code in result.rationale_codes


def test_gap_spanning_midnight_remains_invalid_strategy_input() -> None:
    result = VwapMomentumStrategy().evaluate(
        build_context(
            open_timestamp=datetime(2024, 1, 2, tzinfo=UTC),
            continuous=False,
            indicator_continuous=False,
            current_session_complete=False,
            data_status=DataQualityStatus.GAP,
        )
    )

    assert not result.proposed_intents
    assert result.primary_rationale_code is RationaleCode.NO_SIGNAL_DATA_GAP


def test_duplicate_candle_returns_explainable_rejected_input_without_intent() -> None:
    context = build_context(data_status=DataQualityStatus.DUPLICATE, new_candle=False)

    result = VwapMomentumStrategy().evaluate(context)

    assert result.outcome is StrategyEvaluationOutcome.INPUT_REJECTED
    assert result.rationale_codes == (RationaleCode.NO_SIGNAL_DUPLICATE_CANDLE,)
    assert not result.proposed_intents
    assert result.gate_outcomes[0].gate == "new_unprocessed_candle"
    assert result.gate_outcomes[0].status is GateStatus.FAILED


def test_identical_evaluation_has_identical_evaluation_intent_and_correlation_ids() -> None:
    strategy = VwapMomentumStrategy()
    context = build_context()

    first = strategy.evaluate(context)
    second = strategy.evaluate(context)

    assert first == second
    assert first.evaluation_id == second.evaluation_id
    assert first.proposed_intents[0].intent_id == second.proposed_intents[0].intent_id
    assert first.proposed_intents[0].correlation_id == second.proposed_intents[0].correlation_id

    next_boundary = strategy.evaluate(
        build_context(open_timestamp=DEFAULT_OPEN_TIMESTAMP + timedelta(minutes=15))
    )
    assert first.evaluation_id != next_boundary.evaluation_id
    assert first.proposed_intents[0].intent_id != next_boundary.proposed_intents[0].intent_id


def test_no_signal_result_and_gate_operands_are_immutable() -> None:
    result = VwapMomentumStrategy().evaluate(build_context(volume=Decimal("149")))
    volume_gate = next(
        gate for gate in result.gate_outcomes if gate.gate == "volume_at_or_above_threshold"
    )

    assert not result.proposed_intents
    assert dict(volume_gate.operands)["threshold"] == Decimal("150.0")
    with pytest.raises(FrozenInstanceError):
        attribute = "outcome"
        setattr(result, attribute, StrategyEvaluationOutcome.ENTRY_PROPOSED)


def test_incomplete_candle_cannot_form_strategy_input() -> None:
    with pytest.raises(ValueError, match="confirmed closed"):
        CompletedCandleEvent(
            instrument=BTC_USDT,
            interval=CandleInterval.FIFTEEN_MINUTES,
            open_timestamp=DEFAULT_OPEN_TIMESTAMP,
            close_timestamp=DEFAULT_OPEN_TIMESTAMP + timedelta(minutes=15),
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            volume=Decimal("1"),
            source_identity="incomplete",
            closed=False,
            validation_status=CandleValidationStatus.VALIDATED,
        )

    assert RationaleCode.NO_SIGNAL_INCOMPLETE_CANDLE.value == "NO_SIGNAL_INCOMPLETE_CANDLE"


def test_executable_open_event_is_rejected_by_strategy_boundary() -> None:
    opening_timestamp = DEFAULT_OPEN_TIMESTAMP + timedelta(minutes=15)
    event = ExecutableOpenEvent(
        instrument=BTC_USDT,
        interval=CandleInterval.FIFTEEN_MINUTES,
        opening_timestamp=opening_timestamp,
        executable_reference_open_price=Decimal("107"),
        source_identity="open-only",
        observation_timestamp=opening_timestamp,
    )

    with pytest.raises(TypeError, match="StrategyDecisionContext"):
        VwapMomentumStrategy().evaluate(event)  # type: ignore[arg-type]


def test_restart_restored_position_uses_fixed_state_and_holding_count() -> None:
    position = build_position(
        completed_holding_candles=16,
        last_counted_candle_open_timestamp=DEFAULT_OPEN_TIMESTAMP,
    )
    result = VwapMomentumStrategy().evaluate(build_context(position=position))

    assert result.rationale_codes == (RationaleCode.EXIT_MAX_HOLDING_PERIOD,)
    assert result.proposed_intents[0].proposed_stop_distance == Decimal("3")
    assert result.proposed_intents[0].signal_candle_timestamp == datetime(
        2024,
        1,
        1,
        12,
        15,
        tzinfo=UTC,
    )


def test_no_trade_day_keeps_one_no_signal_explanation_per_boundary() -> None:
    strategy = VwapMomentumStrategy()
    results = tuple(
        strategy.evaluate(
            build_context(
                open_timestamp=datetime(2024, 1, 1, tzinfo=UTC)
                + timedelta(minutes=15 * index),
                close=Decimal("100"),
                daily_vwap=Decimal("101"),
            )
        )
        for index in range(96)
    )

    assert all(not result.proposed_intents for result in results)
    assert all(
        RationaleCode.NO_SIGNAL_CLOSE_NOT_ABOVE_VWAP in result.rationale_codes
        for result in results
    )
    assert len({result.evaluation_id for result in results}) == 96


def test_context_rejects_indicator_from_a_different_boundary() -> None:
    context = build_context()
    shifted_indicators = replace(
        context.indicators,
        signal_candle_open_timestamp=DEFAULT_OPEN_TIMESTAMP + timedelta(minutes=15),
    )

    with pytest.raises(ValueError, match="share one boundary"):
        replace(context, indicators=shifted_indicators)
