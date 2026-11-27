"""Authoritative event-loop vocabulary ordering test."""

from app.backtesting.event_loop import EventLoopStep


def test_authoritative_step_values_preserve_full_order() -> None:
    assert tuple(EventLoopStep) == tuple(sorted(EventLoopStep, key=lambda step: step.value))
    assert len(tuple(EventLoopStep)) == 18
    assert EventLoopStep.DUE_EXITS_EXECUTED.value < EventLoopStep.DUE_ENTRIES_EXECUTED.value
    assert (
        EventLoopStep.RISK_EXITS_EVALUATED.value
        < EventLoopStep.ORDINARY_EXITS_EVALUATED.value
        < EventLoopStep.ENTRIES_EVALUATED.value
    )
