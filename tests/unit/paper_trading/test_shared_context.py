from datetime import UTC, datetime

from app.backtesting.event_loop import checkpoint_id, phase_guard_id
from app.domain.models.state import ProcessingPhase
from app.domain.value_objects.identifiers import RunId, SessionId


def test_run_identity_is_unchanged_and_session_identity_is_separate() -> None:
    run_id = RunId.from_string("40000000-0000-4000-8000-000000000011")
    session_id = SessionId(run_id.value)
    boundary = datetime(2024, 1, 1, tzinfo=UTC)
    legacy = phase_guard_id(
        run_id=run_id,
        phase=ProcessingPhase.CLOSE,
        instrument="BTC/USDT",
        boundary_open_time=boundary,
    )
    generalised = phase_guard_id(
        context_id=run_id,
        phase=ProcessingPhase.CLOSE,
        instrument="BTC/USDT",
        boundary_open_time=boundary,
    )
    paper = phase_guard_id(
        context_id=session_id,
        phase=ProcessingPhase.CLOSE,
        instrument="BTC/USDT",
        boundary_open_time=boundary,
    )
    assert legacy == generalised
    assert paper != generalised
    assert checkpoint_id(run_id=run_id, instrument="BTC/USDT") == checkpoint_id(
        context_id=run_id,
        instrument="BTC/USDT",
    )
    assert checkpoint_id(
        context_id=session_id,
        instrument="BTC/USDT",
    ) != checkpoint_id(context_id=run_id, instrument="BTC/USDT")
