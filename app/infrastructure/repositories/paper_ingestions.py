"""Paper close/open source evidence and candle eligibility persistence."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from hashlib import sha256
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.application.ports.market_data_persistence import (
    CandleMatchKind,
    InstrumentReference,
)
from app.backtesting.replay_cursor import CompletedCloseProjection, ExecutableOpenProjection
from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.market_data import CompletedCandle, InstrumentId
from app.domain.services.candle_validation import (
    canonical_candle_checksum,
    canonical_candle_payload,
)
from app.domain.value_objects.identifiers import CandleId, SessionId
from app.domain.value_objects.time import CandleInterval, ensure_utc
from app.infrastructure.database.mappings.contexts_jobs import ProcessingCheckpointRow
from app.infrastructure.database.mappings.decisions_execution import (
    ExecutableOpenObservationRow,
)
from app.infrastructure.database.mappings.market_data import (
    CandleRow,
    CandleSourceObservationRow,
    PaperCandleIngestionRow,
)
from app.infrastructure.database.mappings.reference_configuration import InstrumentRow
from app.infrastructure.market_data.binance.mapper import stable_candle_id
from app.infrastructure.repositories.market_data._shared import source_symbol
from app.infrastructure.repositories.market_data.candles import (
    SqlAlchemyCanonicalCandleRepository,
)

OBSERVATION_NAMESPACE = UUID("af7cf63a-11b1-58f6-9760-838893529134")
INGESTION_NAMESPACE = UUID("a5353f25-dbc0-534f-85a4-f631c0cb42bc")


class PaperFreshnessStatus(StrEnum):
    FRESH = "FRESH"
    STALE = "STALE"


class PaperContinuityStatus(StrEnum):
    CONTINUOUS = "CONTINUOUS"
    GAP = "GAP"
    OUT_OF_ORDER = "OUT_OF_ORDER"
    CONFLICT = "CONFLICT"


class PaperProcessingStatus(StrEnum):
    RECEIVED = "RECEIVED"
    ELIGIBLE = "ELIGIBLE"
    PROCESSED = "PROCESSED"
    BLOCKED = "BLOCKED"
    DUPLICATE = "DUPLICATE"


@dataclass(frozen=True, slots=True)
class PaperCandleIngestionRecord:
    ingestion_id: UUID
    session_id: SessionId
    projection: CompletedCloseProjection
    received_at: datetime
    freshness_deadline: datetime
    freshness_status: PaperFreshnessStatus
    continuity_status: PaperContinuityStatus
    processing_status: PaperProcessingStatus
    source_observation_id: UUID

    @property
    def eligible(self) -> bool:
        return self.processing_status is PaperProcessingStatus.ELIGIBLE


@dataclass(frozen=True, slots=True)
class PaperOpenObservationRecord:
    source_observation_id: UUID
    projection: ExecutableOpenProjection
    fresh: bool


class PaperIngestionPersistenceError(RuntimeError):
    """Raised when immutable public-data evidence conflicts."""


class SqlAlchemyPaperIngestionRepository:
    """Persist paper source facts without conflating CLOSE and OPEN values."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def record_close(
        self,
        *,
        session_id: SessionId,
        event: CompletedCandleEvent,
        received_at: datetime,
        freshness_tolerance: timedelta,
    ) -> PaperCandleIngestionRecord:
        received = ensure_utc(received_at, "paper candle receipt")
        if freshness_tolerance <= timedelta(0):
            raise ValueError("paper freshness tolerance must be positive")
        reference = self._instrument(event.instrument)
        candle = _completed_candle(event)
        candle_repository = SqlAlchemyCanonicalCandleRepository(self._session)
        match = candle_repository.classify(reference, (candle,))[0]
        deadline = event.close_timestamp + freshness_tolerance
        fresh = received <= deadline
        expected_open = self._expected_open(session_id, reference.persistence_id)
        continuity = _continuity(
            event.open_timestamp,
            expected_open=expected_open,
            conflict=match.kind is CandleMatchKind.CONFLICT,
        )
        if match.kind is CandleMatchKind.NEW:
            candle_repository.insert_new(reference, (match,), ingested_at=received)
        payload = canonical_candle_payload(candle)
        payload_checksum = canonical_candle_checksum(candle)
        outcome = (
            "CONFLICT"
            if match.kind is CandleMatchKind.CONFLICT
            else "IDENTICAL_DUPLICATE"
            if match.kind is CandleMatchKind.IDENTICAL
            else "ACCEPTED"
        )
        observation_id = self._record_source_observation(
            session_id=session_id,
            reference=reference,
            observed_open_time=event.open_timestamp,
            candle_id=match.canonical_candle_id,
            outcome=outcome,
            payload=payload,
            payload_checksum=payload_checksum,
            validation_errors=(
                ("CONFLICTING_CANDLE",)
                if continuity is PaperContinuityStatus.CONFLICT
                else ()
            ),
            observed_at=received,
        )
        existing = self._session.scalar(
            select(PaperCandleIngestionRow).where(
                PaperCandleIngestionRow.paper_session_id == session_id.value,
                PaperCandleIngestionRow.candle_id == match.canonical_candle_id.value,
            )
        )
        if existing is not None:
            return self._record(existing, observation_id)
        status = (
            PaperProcessingStatus.ELIGIBLE
            if fresh and continuity is PaperContinuityStatus.CONTINUOUS
            else PaperProcessingStatus.BLOCKED
        )
        ingestion_id = uuid5(
            INGESTION_NAMESPACE,
            f"{session_id}:{match.canonical_candle_id}",
        )
        self._session.execute(
            insert(PaperCandleIngestionRow)
            .values(
                id=ingestion_id,
                paper_session_id=session_id.value,
                candle_id=match.canonical_candle_id.value,
                instrument_id=reference.persistence_id,
                received_at=received,
                confirmed_closed_at=received,
                freshness_deadline=deadline,
                freshness_status=(
                    PaperFreshnessStatus.FRESH.value
                    if fresh
                    else PaperFreshnessStatus.STALE.value
                ),
                continuity_status=continuity.value,
                processing_status=status.value,
                created_at=received,
            )
            .on_conflict_do_nothing(
                index_elements=(
                    PaperCandleIngestionRow.paper_session_id,
                    PaperCandleIngestionRow.candle_id,
                )
            )
        )
        row = self._session.get(PaperCandleIngestionRow, ingestion_id)
        if row is None:
            raise PaperIngestionPersistenceError("paper ingestion was not persisted")
        return self._record(row, observation_id)

    def record_open(
        self,
        *,
        session_id: SessionId,
        event: ExecutableOpenEvent,
        freshness_deadline: datetime,
    ) -> PaperOpenObservationRecord:
        deadline = ensure_utc(freshness_deadline, "paper open freshness deadline")
        reference = self._instrument(event.instrument)
        payload: dict[str, str | bool] = {
            "executable_reference_open_price": format(
                event.executable_reference_open_price, "f"
            ),
            "instrument": str(event.instrument),
            "interval": event.interval.value,
            "observation_timestamp": event.observation_timestamp.isoformat(),
            "opening_timestamp": event.opening_timestamp.isoformat(),
            "phase": "OPEN",
            "source_identity": event.source_identity,
        }
        checksum = _checksum(payload)
        fresh = event.observation_timestamp <= deadline
        observation_id = self._record_source_observation(
            session_id=session_id,
            reference=reference,
            observed_open_time=event.opening_timestamp,
            candle_id=None,
            outcome="ACCEPTED" if fresh else "INVALID",
            payload=payload,
            payload_checksum=checksum,
            validation_errors=() if fresh else ("DATA_STALE",),
            observed_at=event.observation_timestamp,
        )
        return PaperOpenObservationRecord(
            source_observation_id=observation_id,
            projection=ExecutableOpenProjection(
                historical_candle_id=None,
                instrument_persistence_id=reference.persistence_id,
                instrument=event.instrument,
                interval=event.interval,
                opening_timestamp=event.opening_timestamp,
                executable_reference_open_price=(
                    event.executable_reference_open_price
                ),
                source_identity=event.source_identity,
                source_observation_id=observation_id,
                observation_timestamp=event.observation_timestamp,
            ),
            fresh=fresh,
        )

    def record_missing(
        self,
        *,
        session_id: SessionId,
        instrument: InstrumentId,
        expected_open_time: datetime,
        phase: str,
        observed_at: datetime,
    ) -> UUID:
        if phase not in {"CLOSE", "OPEN"}:
            raise ValueError("missing observation phase must be CLOSE or OPEN")
        expected = ensure_utc(expected_open_time, "missing observation boundary")
        observed = ensure_utc(observed_at, "missing observation time")
        reference = self._instrument(instrument)
        payload: dict[str, str | bool] = {
            "expected_open_timestamp": expected.isoformat(),
            "instrument": str(instrument),
            "missing": True,
            "phase": phase,
        }
        return self._record_source_observation(
            session_id=session_id,
            reference=reference,
            observed_open_time=expected,
            candle_id=None,
            outcome="INCOMPLETE",
            payload=payload,
            payload_checksum=_checksum(payload),
            validation_errors=(f"MISSING_{phase}",),
            observed_at=observed,
        )

    def mark_processed(
        self, ingestion_id: UUID, *, processed_at: datetime
    ) -> PaperCandleIngestionRecord:
        del processed_at
        row = self._session.scalar(
            select(PaperCandleIngestionRow)
            .where(PaperCandleIngestionRow.id == ingestion_id)
            .with_for_update()
        )
        if row is None:
            raise PaperIngestionPersistenceError("paper ingestion does not exist")
        if row.processing_status == PaperProcessingStatus.PROCESSED.value:
            observation = self._latest_observation(SessionId(row.paper_session_id), row.candle_id)
            return self._record(row, observation)
        if row.processing_status != PaperProcessingStatus.ELIGIBLE.value:
            raise PaperIngestionPersistenceError("blocked ingestion cannot be processed")
        row.processing_status = PaperProcessingStatus.PROCESSED.value
        self._session.flush()
        observation = self._latest_observation(SessionId(row.paper_session_id), row.candle_id)
        return self._record(row, observation)

    def processed_closes(
        self, session_id: SessionId
    ) -> tuple[CompletedCloseProjection, ...]:
        rows = self._session.execute(
            select(PaperCandleIngestionRow, CandleRow, InstrumentRow)
            .join(CandleRow, CandleRow.id == PaperCandleIngestionRow.candle_id)
            .join(InstrumentRow, InstrumentRow.id == PaperCandleIngestionRow.instrument_id)
            .where(
                PaperCandleIngestionRow.paper_session_id == session_id.value,
                PaperCandleIngestionRow.processing_status == "PROCESSED",
            )
            .order_by(CandleRow.open_time, InstrumentRow.canonical_symbol)
        ).all()
        return tuple(
            CompletedCloseProjection(
                candle_id=CandleId(candle.id),
                instrument_persistence_id=instrument.id,
                event=_event(candle, instrument),
                canonical_checksum=candle.canonical_checksum,
            )
            for _ingestion, candle, instrument in rows
        )

    def persisted_close_batch(
        self,
        session_id: SessionId,
        close_timestamp: datetime,
    ) -> tuple[PaperCandleIngestionRecord, ...]:
        """Reload immutable CLOSE evidence already received for a boundary."""
        closing = ensure_utc(close_timestamp, "paper recovery close timestamp")
        rows = self._session.execute(
            select(PaperCandleIngestionRow, CandleRow, InstrumentRow)
            .join(CandleRow, CandleRow.id == PaperCandleIngestionRow.candle_id)
            .join(
                InstrumentRow,
                InstrumentRow.id == PaperCandleIngestionRow.instrument_id,
            )
            .where(
                PaperCandleIngestionRow.paper_session_id == session_id.value,
                CandleRow.close_time == closing,
            )
            .order_by(InstrumentRow.canonical_symbol)
        ).all()
        return tuple(
            self._record(
                ingestion,
                self._latest_observation(session_id, candle.id),
            )
            for ingestion, candle, _instrument in rows
        )

    def persisted_open_batch(
        self,
        session_id: SessionId,
        opening_timestamp: datetime,
    ) -> tuple[PaperOpenObservationRecord, ...]:
        """Reload a previously guarded fresh OPEN observation for recovery."""
        opening = ensure_utc(opening_timestamp, "paper recovery open timestamp")
        rows = self._session.execute(
            select(ExecutableOpenObservationRow, InstrumentRow)
            .join(
                InstrumentRow,
                InstrumentRow.id == ExecutableOpenObservationRow.instrument_id,
            )
            .where(
                ExecutableOpenObservationRow.paper_session_id == session_id.value,
                ExecutableOpenObservationRow.opening_timestamp == opening,
            )
            .order_by(InstrumentRow.canonical_symbol)
        ).all()
        recovered = {
            InstrumentId.parse(instrument.canonical_symbol): PaperOpenObservationRecord(
                source_observation_id=row.source_observation_id or row.id,
                projection=ExecutableOpenProjection(
                    historical_candle_id=None,
                    instrument_persistence_id=instrument.id,
                    instrument=InstrumentId.parse(instrument.canonical_symbol),
                    interval=CandleInterval(row.interval_code),
                    opening_timestamp=row.opening_timestamp,
                    executable_reference_open_price=(
                        row.executable_reference_open_price
                    ),
                    source_identity=row.source_identity,
                    source_observation_id=row.source_observation_id,
                    observation_timestamp=row.observation_timestamp,
                ),
                fresh=True,
            )
            for row, instrument in rows
        }
        source_rows = self._session.execute(
            select(CandleSourceObservationRow, InstrumentRow)
            .join(
                InstrumentRow,
                InstrumentRow.id == CandleSourceObservationRow.instrument_id,
            )
            .where(
                CandleSourceObservationRow.paper_session_id == session_id.value,
                CandleSourceObservationRow.observed_open_time == opening,
                CandleSourceObservationRow.candle_id.is_(None),
                CandleSourceObservationRow.outcome == "ACCEPTED",
            )
            .order_by(
                InstrumentRow.canonical_symbol,
                CandleSourceObservationRow.observation_sequence,
            )
        ).all()
        for source, instrument in source_rows:
            instrument_id = InstrumentId.parse(instrument.canonical_symbol)
            if instrument_id in recovered or source.raw_payload.get("phase") != "OPEN":
                continue
            recovered[instrument_id] = _open_source_record(source, instrument)
        return tuple(recovered[item] for item in sorted(recovered, key=str))

    def _record_source_observation(
        self,
        *,
        session_id: SessionId,
        reference: InstrumentReference,
        observed_open_time: datetime,
        candle_id: CandleId | None,
        outcome: str,
        payload: dict[str, str | bool],
        payload_checksum: bytes,
        validation_errors: tuple[str, ...],
        observed_at: datetime,
    ) -> UUID:
        identity = uuid5(
            OBSERVATION_NAMESPACE,
            f"{session_id}:{payload_checksum.hex()}",
        )
        self._session.execute(
            insert(CandleSourceObservationRow)
            .values(
                id=identity,
                source="BINANCE",
                source_symbol=source_symbol(reference.instrument),
                interval_code="15m",
                instrument_id=reference.persistence_id,
                observed_open_time=observed_open_time,
                candle_id=None if candle_id is None else candle_id.value,
                outcome=outcome,
                raw_payload=payload,
                raw_payload_checksum=payload_checksum,
                validation_errors=list(validation_errors),
                job_id=None,
                paper_session_id=session_id.value,
                observed_at=observed_at,
            )
            .on_conflict_do_nothing(
                index_elements=(
                    CandleSourceObservationRow.source,
                    CandleSourceObservationRow.raw_payload_checksum,
                    CandleSourceObservationRow.paper_session_id,
                ),
                index_where=CandleSourceObservationRow.paper_session_id.is_not(None),
            )
        )
        row = self._session.get(CandleSourceObservationRow, identity)
        if row is None or row.raw_payload_checksum != payload_checksum:
            raise PaperIngestionPersistenceError("source observation identity conflicts")
        return identity

    def _instrument(self, instrument: InstrumentId) -> InstrumentReference:
        row = self._session.scalar(
            select(InstrumentRow).where(
                InstrumentRow.canonical_symbol == str(instrument)
            )
        )
        if row is None:
            raise PaperIngestionPersistenceError("paper instrument does not exist")
        return InstrumentReference(row.id, instrument)

    def _expected_open(self, session_id: SessionId, instrument_id: UUID) -> datetime:
        row = self._session.scalar(
            select(ProcessingCheckpointRow).where(
                ProcessingCheckpointRow.paper_session_id == session_id.value,
                ProcessingCheckpointRow.instrument_id == instrument_id,
            )
        )
        if row is None:
            raise PaperIngestionPersistenceError("paper processing checkpoint is missing")
        if row.current_phase == "CLOSE" and row.last_completed_boundary is not None:
            return (
                row.next_expected_open_time
                - CandleInterval.FIFTEEN_MINUTES.duration
            )
        return row.next_expected_open_time

    def _latest_observation(self, session_id: SessionId, candle_id: UUID) -> UUID:
        identity = self._session.scalar(
            select(CandleSourceObservationRow.id)
            .where(
                CandleSourceObservationRow.paper_session_id == session_id.value,
                CandleSourceObservationRow.candle_id == candle_id,
            )
            .order_by(CandleSourceObservationRow.observation_sequence.desc())
            .limit(1)
        )
        if identity is None:
            raise PaperIngestionPersistenceError("paper source observation is missing")
        return identity

    def _record(
        self, row: PaperCandleIngestionRow, observation_id: UUID
    ) -> PaperCandleIngestionRecord:
        candle = self._session.get(CandleRow, row.candle_id)
        instrument = self._session.get(InstrumentRow, row.instrument_id)
        if candle is None or instrument is None:
            raise PaperIngestionPersistenceError("paper ingestion references are missing")
        return PaperCandleIngestionRecord(
            ingestion_id=row.id,
            session_id=SessionId(row.paper_session_id),
            projection=CompletedCloseProjection(
                candle_id=CandleId(candle.id),
                instrument_persistence_id=instrument.id,
                event=_event(candle, instrument),
                canonical_checksum=candle.canonical_checksum,
            ),
            received_at=row.received_at,
            freshness_deadline=row.freshness_deadline,
            freshness_status=PaperFreshnessStatus(row.freshness_status),
            continuity_status=PaperContinuityStatus(row.continuity_status),
            processing_status=PaperProcessingStatus(row.processing_status),
            source_observation_id=observation_id,
        )


def _completed_candle(event: CompletedCandleEvent) -> CompletedCandle:
    return CompletedCandle(
        candle_id=stable_candle_id(event.source_identity),
        instrument=event.instrument,
        interval=event.interval,
        open_timestamp=event.open_timestamp,
        close_timestamp=event.close_timestamp,
        open=event.open,
        high=event.high,
        low=event.low,
        close=event.close,
        volume=event.volume,
        source_identity=event.source_identity,
        closed=event.closed,
        validation_status=event.validation_status,
    )


def _open_source_record(
    source: CandleSourceObservationRow,
    instrument: InstrumentRow,
) -> PaperOpenObservationRecord:
    payload = source.raw_payload
    try:
        opening = datetime.fromisoformat(str(payload["opening_timestamp"]))
        observed = datetime.fromisoformat(str(payload["observation_timestamp"]))
        price = Decimal(str(payload["executable_reference_open_price"]))
        source_identity = str(payload["source_identity"])
    except (KeyError, ValueError, InvalidOperation) as error:
        raise PaperIngestionPersistenceError(
            "persisted paper open observation is invalid"
        ) from error
    return PaperOpenObservationRecord(
        source_observation_id=source.id,
        projection=ExecutableOpenProjection(
            historical_candle_id=None,
            instrument_persistence_id=instrument.id,
            instrument=InstrumentId.parse(instrument.canonical_symbol),
            interval=CandleInterval(source.interval_code),
            opening_timestamp=ensure_utc(opening, "persisted paper open timestamp"),
            executable_reference_open_price=price,
            source_identity=source_identity,
            source_observation_id=source.id,
            observation_timestamp=ensure_utc(
                observed,
                "persisted paper observation timestamp",
            ),
        ),
        fresh=True,
    )


def _event(candle: CandleRow, instrument: InstrumentRow) -> CompletedCandleEvent:
    from app.domain.models.market_data import CandleValidationStatus

    return CompletedCandleEvent(
        instrument=InstrumentId.parse(instrument.canonical_symbol),
        interval=CandleInterval(candle.interval_code),
        open_timestamp=candle.open_time,
        close_timestamp=candle.close_time,
        open=candle.open,
        high=candle.high,
        low=candle.low,
        close=candle.close,
        volume=candle.volume,
        source_identity=candle.source_identifier,
        closed=candle.is_closed,
        validation_status=CandleValidationStatus.VALIDATED,
    )


def _continuity(
    opening: datetime,
    *,
    expected_open: datetime,
    conflict: bool,
) -> PaperContinuityStatus:
    if conflict:
        return PaperContinuityStatus.CONFLICT
    if opening < expected_open:
        return PaperContinuityStatus.OUT_OF_ORDER
    if opening > expected_open:
        return PaperContinuityStatus.GAP
    return PaperContinuityStatus.CONTINUOUS


def _checksum(payload: dict[str, str | bool]) -> bytes:
    encoded = json.dumps(
        payload,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return sha256(encoded).digest()


__all__ = [
    "PaperCandleIngestionRecord",
    "PaperContinuityStatus",
    "PaperFreshnessStatus",
    "PaperIngestionPersistenceError",
    "PaperOpenObservationRecord",
    "PaperProcessingStatus",
    "SqlAlchemyPaperIngestionRepository",
]
