"""Independent phase guard and checkpoint transaction tests."""

from datetime import timedelta
from hashlib import sha256

import pytest

from app.backtesting.event_loop import close_payload_checksum, open_payload_checksum
from app.domain.models.state import ProcessingPhase
from app.infrastructure.repositories.backtesting.processing import (
    ProcessingPersistenceError,
    ProcessingStatus,
    SqlAlchemyProcessingRepository,
)
from app.infrastructure.repositories.backtesting.replay import (
    SqlAlchemySealedReplayRepository,
)
from tests.fixtures.backtesting.builders import START, BacktestDatabaseHarness


def test_close_and_open_guards_advance_one_compound_checkpoint(
    backtest_repository_harness: BacktestDatabaseHarness,
) -> None:
    replay = SqlAlchemySealedReplayRepository(
        backtest_repository_harness.session_factory
    )
    boundary = START + timedelta(minutes=15)
    close = replay.completed_close_batch(
        backtest_repository_harness.dataset_id,
        boundary,
    )[0]
    opening = replay.executable_open_batch(
        backtest_repository_harness.dataset_id,
        boundary,
    )[0]
    close_checksum = close_payload_checksum(
        candle_id=close.candle_id,
        event=close.event,
    )
    open_event = opening.to_event(observation_timestamp=boundary)
    open_checksum = open_payload_checksum(open_event)

    with backtest_repository_harness.session_factory() as session, session.begin():
        processing = SqlAlchemyProcessingRepository(session)
        close_guard = processing.acquire_close(
            run_id=backtest_repository_harness.run_id,
            projection=close,
            payload_checksum=close_checksum,
            acquired_at=boundary,
        )
        assert close_guard.status is ProcessingStatus.PROCESSING
        completed_close = processing.complete_close(
            close_guard,
            state_checksum=sha256(b"close-state").digest(),
            completed_at=boundary,
        )
        assert completed_close.status is ProcessingStatus.COMPLETED

    with backtest_repository_harness.session_factory() as session, session.begin():
        processing = SqlAlchemyProcessingRepository(session)
        replayed_close = processing.acquire_close(
            run_id=backtest_repository_harness.run_id,
            projection=close,
            payload_checksum=close_checksum,
            acquired_at=boundary,
        )
        assert replayed_close.guard_id == close_guard.guard_id
        assert replayed_close.status is ProcessingStatus.COMPLETED
        checkpoint = processing.list_checkpoints(
            backtest_repository_harness.run_id
        )[0]
        assert checkpoint.current_phase is ProcessingPhase.OPEN

        open_guard = processing.acquire_open(
            run_id=backtest_repository_harness.run_id,
            projection=opening,
            event=open_event,
            payload_checksum=open_checksum,
            acquired_at=boundary,
        )
        assert open_guard.guard_id != close_guard.guard_id
        processing.complete_open(
            open_guard,
            state_checksum=sha256(b"open-state").digest(),
            completed_at=boundary,
        )
        checkpoint = processing.list_checkpoints(
            backtest_repository_harness.run_id
        )[0]
        assert checkpoint.current_phase is ProcessingPhase.CLOSE
        assert checkpoint.next_expected_open_time == boundary + timedelta(minutes=15)


def test_duplicate_close_identity_with_different_payload_fails_closed(
    backtest_repository_harness: BacktestDatabaseHarness,
) -> None:
    replay = SqlAlchemySealedReplayRepository(
        backtest_repository_harness.session_factory
    )
    boundary = START + timedelta(minutes=15)
    close = replay.completed_close_batch(
        backtest_repository_harness.dataset_id,
        boundary,
    )[0]

    with backtest_repository_harness.session_factory() as session, session.begin():
        SqlAlchemyProcessingRepository(session).acquire_close(
            run_id=backtest_repository_harness.run_id,
            projection=close,
            payload_checksum=close_payload_checksum(
                candle_id=close.candle_id,
                event=close.event,
            ),
            acquired_at=boundary,
        )

    with (
        pytest.raises(ProcessingPersistenceError, match="conflicts"),
        backtest_repository_harness.session_factory() as session,
        session.begin(),
    ):
        SqlAlchemyProcessingRepository(session).acquire_close(
            run_id=backtest_repository_harness.run_id,
            projection=close,
            payload_checksum=sha256(b"different-payload").digest(),
            acquired_at=boundary,
        )
