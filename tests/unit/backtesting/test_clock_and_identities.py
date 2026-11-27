"""Simulated clock and independent replay identity tests."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from app.backtesting.event_loop import (
    approved_intent_id,
    checkpoint_id,
    phase_guard_id,
)
from app.backtesting.simulated_clock import SimulatedClock
from app.domain.models.state import ProcessingPhase
from app.domain.value_objects.identifiers import IntentId, RunId


def test_simulated_clock_advances_monotonically_in_utc() -> None:
    start = datetime(2024, 1, 1, tzinfo=UTC)
    clock = SimulatedClock(start)

    clock.advance_to(start + timedelta(minutes=15))

    assert clock.now() == start + timedelta(minutes=15)
    with pytest.raises(ValueError, match="backwards"):
        clock.advance_to(start)


def test_simulated_clock_rejects_non_utc_time() -> None:
    with pytest.raises(ValueError, match="timezone-aware UTC"):
        SimulatedClock(datetime(2024, 1, 1))


def test_phase_and_workflow_identities_are_stable_and_separate() -> None:
    run_id = RunId.from_string("40000000-0000-4000-8000-000000000011")
    intent_id = IntentId.from_string("70000000-0000-4000-8000-000000000011")
    boundary = datetime(2024, 1, 1, tzinfo=UTC)
    close = phase_guard_id(
        run_id=run_id,
        phase=ProcessingPhase.CLOSE,
        instrument="BTC/USDT",
        boundary_open_time=boundary,
    )
    opening = phase_guard_id(
        run_id=run_id,
        phase=ProcessingPhase.OPEN,
        instrument="BTC/USDT",
        boundary_open_time=boundary,
    )
    checkpoint = checkpoint_id(run_id=run_id, instrument="BTC/USDT")
    approval = approved_intent_id(
        proposed_intent_id=intent_id,
        decision_checksum=sha256(b"decision").digest(),
    )

    assert close != opening
    assert len({close.value, opening.value, checkpoint.value, approval.value}) == 4
    assert close == phase_guard_id(
        run_id=run_id,
        phase=ProcessingPhase.CLOSE,
        instrument="BTC/USDT",
        boundary_open_time=boundary,
    )
