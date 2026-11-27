from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.backtesting.event_loop import EventLoopStep
from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.market_data import (
    BTC_USDT,
    CandlePage,
    CandleValidationStatus,
    InstrumentId,
    InstrumentRules,
)
from app.domain.models.state import PaperSessionStatus
from app.domain.value_objects.time import CandleInterval
from app.infrastructure.database.mappings.contexts_jobs import ProcessingCheckpointRow
from app.infrastructure.database.mappings.decisions_execution import (
    ExecutableOpenObservationRow,
    ProcessingEventGuardRow,
    StrategyEvaluationRow,
)
from app.infrastructure.database.mappings.market_data import (
    CandleRow,
    PaperCandleIngestionRow,
)
from app.infrastructure.repositories.audit import SqlAlchemyApiAuditRepository
from app.infrastructure.repositories.paper_sessions import (
    PaperSessionRecord,
    SqlAlchemyPaperSessionRepository,
)
from app.infrastructure.services.process_backtest_open import DueOpenService
from app.paper_trading.orchestrator import PaperOrchestrator
from tests.integration.paper_trading.conftest import NOW, PaperRepositoryHarness

FIRST_OPEN = NOW.replace(minute=0)
FIRST_BOUNDARY = FIRST_OPEN + timedelta(minutes=15)


class FakePaperClock:
    def __init__(self, now: datetime) -> None:
        self.current = now

    def now(self) -> datetime:
        return self.current

    def advance_to(self, event_time: datetime) -> None:
        if event_time < self.current:
            raise ValueError("fake paper clock cannot move backwards")
        self.current = event_time

    def wait_until(self, event_time: datetime) -> None:
        self.advance_to(event_time)


class CurrentFixtureProvider:
    def __init__(self, clock: FakePaperClock, *, missing_open: bool = False) -> None:
        self.clock = clock
        self.missing_open = missing_open

    def get_completed_candle_event(
        self,
        instrument: InstrumentId,
        interval: CandleInterval,
        expected_open_timestamp: datetime,
    ) -> CompletedCandleEvent:
        base = Decimal("100") if instrument == BTC_USDT else Decimal("50")
        symbol = "BTCUSDT" if instrument == BTC_USDT else "ETHUSDT"
        return CompletedCandleEvent(
            instrument=instrument,
            interval=interval,
            open_timestamp=expected_open_timestamp,
            close_timestamp=expected_open_timestamp + interval.duration,
            open=base,
            high=base + Decimal("2"),
            low=base - Decimal("1"),
            close=base + Decimal("1"),
            volume=Decimal("10"),
            source_identity=(
                f"BINANCE:{symbol}:15m:{int(expected_open_timestamp.timestamp() * 1000)}"
            ),
            closed=True,
            validation_status=CandleValidationStatus.VALIDATED,
        )

    def observe_executable_open(
        self,
        instrument: InstrumentId,
        interval: CandleInterval,
        expected_opening_timestamp: datetime,
    ) -> ExecutableOpenEvent | None:
        if self.missing_open:
            return None
        base = Decimal("101") if instrument == BTC_USDT else Decimal("51")
        symbol = "BTCUSDT" if instrument == BTC_USDT else "ETHUSDT"
        return ExecutableOpenEvent(
            instrument=instrument,
            interval=interval,
            opening_timestamp=expected_opening_timestamp,
            executable_reference_open_price=base,
            source_identity=(
                f"BINANCE:{symbol}:15m:{int(expected_opening_timestamp.timestamp() * 1000)}"
            ),
            observation_timestamp=self.clock.now(),
        )

    def get_completed_candles(
        self,
        instrument: InstrumentId,
        interval: CandleInterval,
        start: datetime,
        end: datetime,
        cursor: str | None = None,
    ) -> CandlePage:
        raise AssertionError("paper loop must not read sealed historical pages")

    def get_instrument_rules(self, instrument: InstrumentId) -> InstrumentRules:
        raise AssertionError("paper loop uses snapshotted instrument rules")


def test_shared_close_open_loop_restarts_without_duplicate_facts(
    paper_repository_harness: PaperRepositoryHarness,
) -> None:
    harness = paper_repository_harness
    session_record = create_and_start(harness, "authoritative")
    clock = FakePaperClock(NOW)
    orchestrator = PaperOrchestrator(
        session_factory=harness.session_factory,
        market_data=CurrentFixtureProvider(clock),
        clock=clock,
        wait_until=clock.wait_until,
    )
    first = orchestrator.run(session_record.session_id, maximum_boundaries=1)
    assert first.status is PaperSessionStatus.RUNNING
    assert first.processed_boundaries == 1
    assert_semantic_order(first.trace)

    with harness.session_factory() as session:
        counts_after_first = counts(session, session_record)
        checkpoints = tuple(
            session.scalars(
                select(ProcessingCheckpointRow).where(
                    ProcessingCheckpointRow.paper_session_id == session_record.session_id.value
                )
            )
        )
        future_candle_count = session.scalar(
            select(func.count(CandleRow.id)).where(CandleRow.open_time == FIRST_BOUNDARY)
        )
    assert counts_after_first == (2, 2, 4, 2)
    assert all(item.current_phase == "CLOSE" for item in checkpoints)
    assert all(
        item.next_expected_open_time == FIRST_BOUNDARY + timedelta(minutes=15)
        for item in checkpoints
    )
    assert future_candle_count == 0

    second = orchestrator.run(session_record.session_id, maximum_boundaries=1)
    assert second.processed_boundaries == 1
    assert_semantic_order(second.trace)
    with harness.session_factory() as session:
        assert counts(session, session_record) == (4, 4, 8, 4)
        assert (
            session.scalar(
                select(func.count(StrategyEvaluationRow.id)).where(
                    StrategyEvaluationRow.paper_session_id == session_record.session_id.value,
                    StrategyEvaluationRow.backtest_run_id.is_not(None),
                )
            )
            == 0
        )


def test_missing_executable_open_pauses_without_skipping_open_phase(
    paper_repository_harness: PaperRepositoryHarness,
) -> None:
    harness = paper_repository_harness
    session_record = create_and_start(harness, "missing-open")
    clock = FakePaperClock(NOW)
    result = PaperOrchestrator(
        session_factory=harness.session_factory,
        market_data=CurrentFixtureProvider(clock, missing_open=True),
        clock=clock,
        wait_until=clock.wait_until,
    ).run(session_record.session_id, maximum_boundaries=1)
    assert result.status is PaperSessionStatus.PAUSED
    assert result.processed_boundaries == 0
    with harness.session_factory() as session:
        checkpoints = tuple(
            session.scalars(
                select(ProcessingCheckpointRow).where(
                    ProcessingCheckpointRow.paper_session_id == session_record.session_id.value
                )
            )
        )
        open_guards = session.scalar(
            select(func.count(ProcessingEventGuardRow.id)).where(
                ProcessingEventGuardRow.paper_session_id == session_record.session_id.value,
                ProcessingEventGuardRow.event_phase == "OPEN",
            )
        )
    assert all(item.current_phase == "OPEN" for item in checkpoints)
    assert open_guards == 0


@pytest.mark.parametrize("after_guard", [False, True], ids=("source", "guard"))
def test_interrupted_open_reuses_persisted_evidence_after_freshness_window(
    paper_repository_harness: PaperRepositoryHarness,
    monkeypatch: pytest.MonkeyPatch,
    after_guard: bool,
) -> None:
    harness = paper_repository_harness
    session_record = create_and_start(harness, "open-recovery")
    clock = FakePaperClock(NOW)
    orchestrator = PaperOrchestrator(
        session_factory=harness.session_factory,
        market_data=CurrentFixtureProvider(clock),
        clock=clock,
        wait_until=clock.wait_until,
    )
    original = DueOpenService._acquire_guards
    interrupted = False

    def acquire_then_interrupt(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal interrupted
        if not interrupted and not after_guard:
            interrupted = True
            raise RuntimeError("open interrupted after observation persistence")
        guards = original(self, *args, **kwargs)
        if not interrupted:
            interrupted = True
            raise RuntimeError("open interrupted after observation persistence")
        return guards

    monkeypatch.setattr(DueOpenService, "_acquire_guards", acquire_then_interrupt)
    with pytest.raises(RuntimeError, match="open interrupted"):
        orchestrator.run(session_record.session_id, maximum_boundaries=1)
    monkeypatch.setattr(DueOpenService, "_acquire_guards", original)
    clock.advance_to(FIRST_BOUNDARY + timedelta(seconds=61))

    recovered = orchestrator.run(session_record.session_id, maximum_boundaries=1)
    assert recovered.status is PaperSessionStatus.RUNNING
    assert recovered.processed_boundaries == 1
    with harness.session_factory() as session:
        assert counts(session, session_record) == (2, 2, 4, 2)
        checkpoints = tuple(
            session.scalars(
                select(ProcessingCheckpointRow).where(
                    ProcessingCheckpointRow.paper_session_id == session_record.session_id.value
                )
            )
        )
    assert all(item.current_phase == "CLOSE" for item in checkpoints)


def test_controlled_stop_occurs_only_at_safe_close_phase(
    paper_repository_harness: PaperRepositoryHarness,
) -> None:
    harness = paper_repository_harness
    session_record = create_and_start(harness, "controlled-stop")
    clock = FakePaperClock(NOW)
    orchestrator = PaperOrchestrator(
        session_factory=harness.session_factory,
        market_data=CurrentFixtureProvider(clock),
        clock=clock,
        wait_until=clock.wait_until,
    )
    orchestrator.run(session_record.session_id, maximum_boundaries=1)
    with harness.session_factory() as session, session.begin():
        requested = SqlAlchemyPaperSessionRepository(session).request_stop(
            session_record.session_id,
            requested_at=clock.now(),
        )
    assert requested.status is PaperSessionStatus.STOP_REQUESTED
    stopped = orchestrator.run(session_record.session_id)
    assert stopped.status is PaperSessionStatus.STOPPED
    assert stopped.processed_boundaries == 0


def create_and_start(
    harness: PaperRepositoryHarness,
    suffix: str,
) -> PaperSessionRecord:
    with harness.session_factory() as session, session.begin():
        repository = SqlAlchemyPaperSessionRepository(session)
        created = repository.add_or_get(
            session_key=f"phase15-e2e:{harness.key}:{suffix}",
            configuration=harness.configuration,
            opening_quote_balance=Decimal("10000"),
            created_at=NOW,
        )
        audit = SqlAlchemyApiAuditRepository(session).add_success(
            event_type="PAPER_SESSION_START_REQUESTED",
            actor_id="phase15-e2e",
            request_id=uuid4(),
            correlation_id=uuid4(),
            idempotency_key=f"{harness.key}:{suffix}",
            target_type="PAPER_SESSION",
            target_id=created.session_id.value,
            request_checksum="c" * 64,
            after_state={"status": "start_requested"},
            occurred_at=NOW,
        )
        return repository.request_start(
            created.session_id,
            start_audit_event_id=audit.audit_id,
            first_candle_open=FIRST_OPEN,
            poll_after=FIRST_BOUNDARY + timedelta(seconds=2),
            requested_at=NOW,
            configuration=harness.configuration,
        )


def counts(session: object, record: PaperSessionRecord) -> tuple[int, int, int, int]:
    from sqlalchemy.orm import Session

    assert isinstance(session, Session)
    context = record.session_id.value
    return (
        session.scalar(
            select(func.count(StrategyEvaluationRow.id)).where(
                StrategyEvaluationRow.paper_session_id == context
            )
        )
        or 0,
        session.scalar(
            select(func.count(PaperCandleIngestionRow.id)).where(
                PaperCandleIngestionRow.paper_session_id == context,
                PaperCandleIngestionRow.processing_status == "PROCESSED",
            )
        )
        or 0,
        session.scalar(
            select(func.count(ProcessingEventGuardRow.id)).where(
                ProcessingEventGuardRow.paper_session_id == context
            )
        )
        or 0,
        session.scalar(
            select(func.count(ExecutableOpenObservationRow.id)).where(
                ExecutableOpenObservationRow.paper_session_id == context
            )
        )
        or 0,
    )


def assert_semantic_order(trace: tuple[object, ...]) -> None:
    steps = [item.step for item in trace if hasattr(item, "step")]
    close_steps = (
        EventLoopStep.CANDLE_CLOSED,
        EventLoopStep.COMPLETED_CANDLE_EMITTED,
        EventLoopStep.CONTINUITY_VALIDATED,
        EventLoopStep.INDICATORS_UPDATED,
        EventLoopStep.HOLDING_CANDLE_COUNTED,
        EventLoopStep.RISK_EXITS_EVALUATED,
        EventLoopStep.ORDINARY_EXITS_EVALUATED,
        EventLoopStep.ENTRIES_EVALUATED,
        EventLoopStep.CLOSE_FACTS_PERSISTED,
    )
    assert tuple(steps[:9]) == close_steps
    assert tuple(steps[9:18]) == close_steps
    assert tuple(steps[18:]) == (
        EventLoopStep.NEXT_OPEN_REACHED,
        EventLoopStep.EXECUTABLE_OPEN_EMITTED,
        EventLoopStep.EXECUTABLE_OPEN_EMITTED,
        EventLoopStep.DUE_EXITS_EXECUTED,
        EventLoopStep.DUE_ENTRY_RISK_RECHECKED,
        EventLoopStep.DUE_ENTRIES_EXECUTED,
        EventLoopStep.FILLS_ACCOUNTING_PERSISTED,
        EventLoopStep.BOUNDARY_CONSISTENCY_VERIFIED,
        EventLoopStep.OPEN_CHECKPOINT_COMMITTED,
        EventLoopStep.FUTURE_FIELDS_HIDDEN,
    )
    records = [item for item in trace if hasattr(item, "subject")]
    assert records[0].subject == "BTC/USDT"
    assert records[9].subject == "ETH/USDT"
