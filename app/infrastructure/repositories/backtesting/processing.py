"""Independent CLOSE/OPEN guards and compound processing checkpoints."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.backtesting.event_loop import (
    checkpoint_id,
    phase_guard_id,
    processing_state_checksum,
)
from app.backtesting.replay_cursor import (
    CompletedCloseProjection,
    ExecutableOpenProjection,
)
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.market_data import InstrumentId
from app.domain.models.state import ProcessingPhase
from app.domain.value_objects.identifiers import (
    CandleId,
    ProcessingCheckpointId,
    ProcessingGuardId,
    RunId,
    SessionId,
    TradingContextId,
    trading_context_key,
)
from app.domain.value_objects.time import CandleInterval, ensure_utc
from app.infrastructure.database.mappings.contexts_jobs import ProcessingCheckpointRow
from app.infrastructure.database.mappings.decisions_execution import (
    ExecutableOpenObservationRow,
    ProcessingEventGuardRow,
)

OPEN_OBSERVATION_NAMESPACE = UUID("bf807d2f-bc4f-55a4-9371-5fd6d478aa4a")


class ProcessingStatus(StrEnum):
    """Persisted phase-guard lifecycle."""

    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class ProcessingPersistenceError(RuntimeError):
    """Raised when a stable phase identity conflicts with committed evidence."""


@dataclass(frozen=True, slots=True)
class ProcessingGuardRecord:
    """One immutable phase identity plus its completion projection."""

    guard_id: ProcessingGuardId
    event_identity: str
    context_id: TradingContextId
    instrument_persistence_id: UUID
    instrument: InstrumentId
    phase: ProcessingPhase
    boundary_open_time: datetime
    payload_checksum: bytes
    status: ProcessingStatus
    completed_at: datetime | None
    completed_candle_id: CandleId | None = None
    executable_open_observation_id: UUID | None = None

    @property
    def run_id(self) -> RunId:
        """Retain the Phase 11 run accessor for backtest callers."""
        if not isinstance(self.context_id, RunId):
            raise AttributeError("paper processing guard has no backtest run")
        return self.context_id


@dataclass(frozen=True, slots=True)
class ProcessingCheckpointRecord:
    """Recoverable per-instrument compound cursor."""

    checkpoint_id: ProcessingCheckpointId
    context_id: TradingContextId
    instrument_persistence_id: UUID
    instrument: InstrumentId
    last_completed_candle_id: CandleId | None
    last_completed_boundary: datetime | None
    next_expected_open_time: datetime
    current_phase: ProcessingPhase
    close_processing_status: str
    open_processing_status: str
    state_checksum: bytes
    lock_version: int

    @property
    def run_id(self) -> RunId:
        """Retain the Phase 11 run accessor for backtest callers."""
        if not isinstance(self.context_id, RunId):
            raise AttributeError("paper processing checkpoint has no backtest run")
        return self.context_id


class SqlAlchemyProcessingRepository:
    """Persist independent phase guards and advance checkpoints monotonically."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add_initial_checkpoint(
        self,
        *,
        context_id: TradingContextId | None = None,
        run_id: RunId | None = None,
        instrument_persistence_id: UUID,
        instrument: InstrumentId,
        first_open_time: datetime,
        created_at: datetime,
    ) -> ProcessingCheckpointRecord:
        context = _resolve_context(context_id=context_id, run_id=run_id)
        first = ensure_utc(first_open_time, "initial checkpoint opening")
        now = ensure_utc(created_at, "initial checkpoint creation")
        identity = checkpoint_id(context_id=context, instrument=str(instrument))
        initial_checksum = processing_state_checksum(
            "checkpoint-v1",
            trading_context_key(context),
            str(instrument),
            first.isoformat(),
            ProcessingPhase.CLOSE.value,
        )
        self._session.execute(
            insert(ProcessingCheckpointRow)
            .values(
                id=identity.value,
                **_context_values(context),
                instrument_id=instrument_persistence_id,
                last_completed_candle_id=None,
                last_completed_boundary=None,
                next_expected_open_time=first,
                current_phase="CLOSE",
                close_event_identity=None,
                close_payload_checksum=None,
                close_processing_status="PENDING",
                open_event_identity=None,
                open_payload_checksum=None,
                open_processing_status="PENDING",
                last_close_event_guard_id=None,
                last_open_event_guard_id=None,
                state_checksum=initial_checksum,
                lock_version=0,
                updated_at=now,
            )
            .on_conflict_do_nothing()
        )
        row = self._session.get(ProcessingCheckpointRow, identity.value)
        if row is None:
            raise ProcessingPersistenceError("checkpoint insert was not readable")
        record = self._checkpoint(row)
        if (
            record.context_id != context
            or record.instrument_persistence_id != instrument_persistence_id
        ):
            raise ProcessingPersistenceError("checkpoint identity conflicts")
        return record

    def acquire_close(
        self,
        *,
        context_id: TradingContextId | None = None,
        run_id: RunId | None = None,
        projection: CompletedCloseProjection,
        payload_checksum: bytes,
        acquired_at: datetime,
    ) -> ProcessingGuardRecord:
        context = _resolve_context(context_id=context_id, run_id=run_id)
        event = projection.event
        guard_id = phase_guard_id(
            context_id=context,
            phase=ProcessingPhase.CLOSE,
            instrument=str(event.instrument),
            boundary_open_time=event.open_timestamp,
        )
        return self._acquire(
            guard_id=guard_id,
            event_identity=f"close:{guard_id}",
            context_id=context,
            instrument_persistence_id=projection.instrument_persistence_id,
            instrument=event.instrument,
            phase=ProcessingPhase.CLOSE,
            boundary_open_time=event.open_timestamp,
            payload_checksum=payload_checksum,
            completed_candle_id=projection.candle_id,
            executable_open_observation_id=None,
            acquired_at=acquired_at,
        )

    def acquire_open(
        self,
        *,
        context_id: TradingContextId | None = None,
        run_id: RunId | None = None,
        projection: ExecutableOpenProjection,
        event: ExecutableOpenEvent,
        payload_checksum: bytes,
        acquired_at: datetime,
    ) -> ProcessingGuardRecord:
        context = _resolve_context(context_id=context_id, run_id=run_id)
        guard_id = phase_guard_id(
            context_id=context,
            phase=ProcessingPhase.OPEN,
            instrument=str(event.instrument),
            boundary_open_time=event.opening_timestamp,
        )
        context_key = trading_context_key(context)
        observation_id = uuid5(OPEN_OBSERVATION_NAMESPACE, f"{context_key}|{guard_id}")
        observation_identity = f"open-observation:{context_key}:{guard_id}"
        self._session.execute(
            insert(ExecutableOpenObservationRow)
            .values(
                id=observation_id,
                event_identity=observation_identity,
                **_context_values(context),
                instrument_id=projection.instrument_persistence_id,
                interval_code=event.interval.value,
                opening_timestamp=event.opening_timestamp,
                executable_reference_open_price=(
                    event.executable_reference_open_price
                ),
                source="BINANCE",
                source_identity=event.source_identity,
                observation_timestamp=event.observation_timestamp,
                historical_candle_id=(
                    None
                    if projection.historical_candle_id is None
                    else projection.historical_candle_id.value
                ),
                source_observation_id=projection.source_observation_id,
                observation_checksum=payload_checksum,
                created_at=acquired_at,
            )
            .on_conflict_do_nothing()
        )
        observation = self._session.scalar(
            select(ExecutableOpenObservationRow).where(
                ExecutableOpenObservationRow.event_identity == observation_identity
            )
        )
        if observation is None or (
            observation.id != observation_id
            or observation.observation_checksum != payload_checksum
            or observation.historical_candle_id
            != (
                None
                if projection.historical_candle_id is None
                else projection.historical_candle_id.value
            )
            or observation.source_observation_id != projection.source_observation_id
        ):
            raise ProcessingPersistenceError("executable-open observation conflicts")
        return self._acquire(
            guard_id=guard_id,
            event_identity=f"open:{guard_id}",
            context_id=context,
            instrument_persistence_id=projection.instrument_persistence_id,
            instrument=event.instrument,
            phase=ProcessingPhase.OPEN,
            boundary_open_time=event.opening_timestamp,
            payload_checksum=payload_checksum,
            completed_candle_id=None,
            executable_open_observation_id=observation_id,
            acquired_at=acquired_at,
        )

    def complete_close(
        self,
        guard: ProcessingGuardRecord,
        *,
        state_checksum: bytes,
        completed_at: datetime,
    ) -> ProcessingGuardRecord:
        if guard.phase is not ProcessingPhase.CLOSE or guard.completed_candle_id is None:
            raise ProcessingPersistenceError("close completion requires a close guard")
        row = self._lock_guard(guard)
        if row.status == ProcessingStatus.COMPLETED.value:
            return self._guard(row)
        checkpoint = self._lock_checkpoint(
            guard.context_id, guard.instrument_persistence_id
        )
        completed = ensure_utc(completed_at, "close completion")
        row.status = ProcessingStatus.COMPLETED.value
        row.completed_at = completed
        checkpoint.last_completed_candle_id = guard.completed_candle_id.value
        checkpoint.last_completed_boundary = completed
        checkpoint.next_expected_open_time = completed
        checkpoint.current_phase = "OPEN"
        checkpoint.close_event_identity = guard.event_identity
        checkpoint.close_payload_checksum = guard.payload_checksum
        checkpoint.close_processing_status = "COMPLETED"
        checkpoint.open_event_identity = None
        checkpoint.open_payload_checksum = None
        checkpoint.open_processing_status = "PENDING"
        checkpoint.last_close_event_guard_id = guard.guard_id.value
        checkpoint.state_checksum = state_checksum
        checkpoint.lock_version += 1
        checkpoint.updated_at = completed
        self._session.flush()
        return self._guard(row)

    def complete_open(
        self,
        guard: ProcessingGuardRecord,
        *,
        state_checksum: bytes,
        completed_at: datetime,
    ) -> ProcessingGuardRecord:
        if (
            guard.phase is not ProcessingPhase.OPEN
            or guard.executable_open_observation_id is None
        ):
            raise ProcessingPersistenceError("open completion requires an open guard")
        row = self._lock_guard(guard)
        if row.status == ProcessingStatus.COMPLETED.value:
            return self._guard(row)
        checkpoint = self._lock_checkpoint(
            guard.context_id, guard.instrument_persistence_id
        )
        completed = ensure_utc(completed_at, "open completion")
        row.status = ProcessingStatus.COMPLETED.value
        row.completed_at = completed
        checkpoint.next_expected_open_time = (
            guard.boundary_open_time + CandleInterval.FIFTEEN_MINUTES.duration
        )
        checkpoint.current_phase = "CLOSE"
        checkpoint.close_event_identity = None
        checkpoint.close_payload_checksum = None
        checkpoint.close_processing_status = "PENDING"
        checkpoint.open_event_identity = guard.event_identity
        checkpoint.open_payload_checksum = guard.payload_checksum
        checkpoint.open_processing_status = "COMPLETED"
        checkpoint.last_open_event_guard_id = guard.guard_id.value
        checkpoint.state_checksum = state_checksum
        checkpoint.lock_version += 1
        checkpoint.updated_at = completed
        self._session.flush()
        return self._guard(row)

    def get_guard(
        self,
        *,
        context_id: TradingContextId | None = None,
        run_id: RunId | None = None,
        instrument_persistence_id: UUID,
        phase: ProcessingPhase,
        boundary_open_time: datetime,
    ) -> ProcessingGuardRecord | None:
        context = _resolve_context(context_id=context_id, run_id=run_id)
        context_column = (
            ProcessingEventGuardRow.backtest_run_id
            if isinstance(context, RunId)
            else ProcessingEventGuardRow.paper_session_id
        )
        row = self._session.scalar(
            select(ProcessingEventGuardRow).where(
                context_column == context.value,
                ProcessingEventGuardRow.instrument_id == instrument_persistence_id,
                ProcessingEventGuardRow.event_phase == phase.value.upper(),
                ProcessingEventGuardRow.boundary_open_time == boundary_open_time,
            )
        )
        return None if row is None else self._guard(row)

    def list_checkpoints(
        self, context_id: TradingContextId
    ) -> tuple[ProcessingCheckpointRecord, ...]:
        context_column = (
            ProcessingCheckpointRow.backtest_run_id
            if isinstance(context_id, RunId)
            else ProcessingCheckpointRow.paper_session_id
        )
        rows = self._session.scalars(
            select(ProcessingCheckpointRow)
            .where(context_column == context_id.value)
            .order_by(ProcessingCheckpointRow.instrument_id)
        )
        return tuple(self._checkpoint(row) for row in rows)

    def _acquire(
        self,
        *,
        guard_id: ProcessingGuardId,
        event_identity: str,
        context_id: TradingContextId,
        instrument_persistence_id: UUID,
        instrument: InstrumentId,
        phase: ProcessingPhase,
        boundary_open_time: datetime,
        payload_checksum: bytes,
        completed_candle_id: CandleId | None,
        executable_open_observation_id: UUID | None,
        acquired_at: datetime,
    ) -> ProcessingGuardRecord:
        if len(payload_checksum) != 32:
            raise ValueError("guard payload checksum must contain 32 bytes")
        self._session.execute(
            insert(ProcessingEventGuardRow)
            .values(
                id=guard_id.value,
                event_identity=event_identity,
                **_context_values(context_id),
                instrument_id=instrument_persistence_id,
                interval_code=CandleInterval.FIFTEEN_MINUTES.value,
                event_phase=phase.value.upper(),
                boundary_open_time=boundary_open_time,
                completed_candle_id=(
                    None if completed_candle_id is None else completed_candle_id.value
                ),
                executable_open_observation_id=executable_open_observation_id,
                payload_checksum=payload_checksum,
                status=ProcessingStatus.PROCESSING.value,
                created_at=acquired_at,
                completed_at=None,
            )
            .on_conflict_do_nothing()
        )
        row = self._session.scalar(
            select(ProcessingEventGuardRow)
            .where(ProcessingEventGuardRow.event_identity == event_identity)
            .with_for_update()
        )
        if row is None:
            raise ProcessingPersistenceError("phase guard insert was not readable")
        record = self._guard(row)
        if (
            record.guard_id != guard_id
            or record.context_id != context_id
            or record.instrument_persistence_id != instrument_persistence_id
            or record.phase is not phase
            or record.boundary_open_time != boundary_open_time
            or record.payload_checksum != payload_checksum
            or record.completed_candle_id != completed_candle_id
            or record.executable_open_observation_id
            != executable_open_observation_id
        ):
            raise ProcessingPersistenceError("phase guard identity conflicts")
        return record

    def _lock_guard(self, guard: ProcessingGuardRecord) -> ProcessingEventGuardRow:
        row = self._session.scalar(
            select(ProcessingEventGuardRow)
            .where(ProcessingEventGuardRow.id == guard.guard_id.value)
            .with_for_update()
        )
        if row is None or self._guard(row) != guard:
            raise ProcessingPersistenceError("phase guard changed before completion")
        return row

    def _lock_checkpoint(
        self, context_id: TradingContextId, instrument_persistence_id: UUID
    ) -> ProcessingCheckpointRow:
        context_column = (
            ProcessingCheckpointRow.backtest_run_id
            if isinstance(context_id, RunId)
            else ProcessingCheckpointRow.paper_session_id
        )
        row = self._session.scalar(
            select(ProcessingCheckpointRow)
            .where(
                context_column == context_id.value,
                ProcessingCheckpointRow.instrument_id == instrument_persistence_id,
            )
            .with_for_update()
        )
        if row is None:
            raise ProcessingPersistenceError("processing checkpoint does not exist")
        return row

    @staticmethod
    def _guard(row: ProcessingEventGuardRow) -> ProcessingGuardRecord:
        from app.infrastructure.database.mappings.reference_configuration import (
            InstrumentRow,
        )

        session = Session.object_session(row)
        if session is None:
            raise ProcessingPersistenceError("phase guard is detached")
        instrument = session.get(InstrumentRow, row.instrument_id)
        if instrument is None:
            raise ProcessingPersistenceError("phase guard references are incomplete")
        return ProcessingGuardRecord(
            guard_id=ProcessingGuardId(row.id),
            event_identity=row.event_identity,
            context_id=_context_from_columns(
                row.backtest_run_id, row.paper_session_id
            ),
            instrument_persistence_id=row.instrument_id,
            instrument=InstrumentId.parse(instrument.canonical_symbol),
            phase=ProcessingPhase(row.event_phase.lower()),
            boundary_open_time=row.boundary_open_time,
            payload_checksum=row.payload_checksum,
            status=ProcessingStatus(row.status),
            completed_at=row.completed_at,
            completed_candle_id=(
                None if row.completed_candle_id is None else CandleId(row.completed_candle_id)
            ),
            executable_open_observation_id=row.executable_open_observation_id,
        )

    @staticmethod
    def _checkpoint(row: ProcessingCheckpointRow) -> ProcessingCheckpointRecord:
        from app.infrastructure.database.mappings.reference_configuration import (
            InstrumentRow,
        )

        session = Session.object_session(row)
        if session is None:
            raise ProcessingPersistenceError("checkpoint is detached")
        instrument = session.get(InstrumentRow, row.instrument_id)
        if instrument is None:
            raise ProcessingPersistenceError("checkpoint references are incomplete")
        return ProcessingCheckpointRecord(
            checkpoint_id=ProcessingCheckpointId(row.id),
            context_id=_context_from_columns(
                row.backtest_run_id, row.paper_session_id
            ),
            instrument_persistence_id=row.instrument_id,
            instrument=InstrumentId.parse(instrument.canonical_symbol),
            last_completed_candle_id=(
                None
                if row.last_completed_candle_id is None
                else CandleId(row.last_completed_candle_id)
            ),
            last_completed_boundary=row.last_completed_boundary,
            next_expected_open_time=row.next_expected_open_time,
            current_phase=ProcessingPhase(row.current_phase.lower()),
            close_processing_status=row.close_processing_status,
            open_processing_status=row.open_processing_status,
            state_checksum=row.state_checksum,
            lock_version=row.lock_version,
        )


def _resolve_context(
    *,
    context_id: TradingContextId | None,
    run_id: RunId | None,
) -> TradingContextId:
    if context_id is not None and run_id is not None:
        raise ValueError("provide context_id or legacy run_id, not both")
    resolved = context_id if context_id is not None else run_id
    if not isinstance(resolved, RunId | SessionId):
        raise TypeError("processing requires a RunId or SessionId")
    return resolved


def _context_values(context_id: TradingContextId) -> dict[str, UUID | None]:
    if isinstance(context_id, RunId):
        return {"backtest_run_id": context_id.value, "paper_session_id": None}
    return {"backtest_run_id": None, "paper_session_id": context_id.value}


def _context_from_columns(
    backtest_run_id: UUID | None,
    paper_session_id: UUID | None,
) -> TradingContextId:
    if (backtest_run_id is None) == (paper_session_id is None):
        raise ProcessingPersistenceError("processing context references are invalid")
    if backtest_run_id is not None:
        return RunId(backtest_run_id)
    if paper_session_id is None:
        raise AssertionError("paper context identity disappeared")
    return SessionId(paper_session_id)


__all__ = [
    "ProcessingCheckpointRecord",
    "ProcessingGuardRecord",
    "ProcessingPersistenceError",
    "ProcessingStatus",
    "SqlAlchemyProcessingRepository",
]
