"""Transaction-neutral persistence contracts for historical market-data import."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

from app.domain.models.market_data import CompletedCandle, InstrumentId, InstrumentRules
from app.domain.value_objects.identifiers import CandleId, DatasetId, JobId
from app.domain.value_objects.time import CandleInterval

type ObservationPayload = dict[str, str | bool]


class HistoricalDatasetStatus(StrEnum):
    """Persistent historical-dataset lifecycle."""

    BUILDING = "BUILDING"
    VALIDATING = "VALIDATING"
    SEALED = "SEALED"
    FAILED = "FAILED"


class ImportCheckpointState(StrEnum):
    """Persistent per-instrument import progress."""

    PENDING = "PENDING"
    IMPORTING = "IMPORTING"
    COMPLETE = "COMPLETE"
    PAUSED = "PAUSED"
    FAILED = "FAILED"


class CandleMatchKind(StrEnum):
    """Canonical database comparison outcome."""

    NEW = "NEW"
    IDENTICAL = "IDENTICAL"
    CONFLICT = "CONFLICT"


class SourceObservationOutcome(StrEnum):
    """Append-oriented source-observation outcomes from the approved schema."""

    ACCEPTED = "ACCEPTED"
    IDENTICAL_DUPLICATE = "IDENTICAL_DUPLICATE"
    INCOMPLETE = "INCOMPLETE"
    INVALID = "INVALID"
    CONFLICT = "CONFLICT"


@dataclass(frozen=True, slots=True)
class InstrumentReference:
    """Database identity paired with its exchange-neutral domain identity."""

    persistence_id: UUID
    instrument: InstrumentId


@dataclass(frozen=True, slots=True)
class HistoricalDatasetRecord:
    """Persistent dataset state used by import and sealing services."""

    dataset_id: DatasetId
    dataset_key: str
    source: str
    interval: CandleInterval
    requested_start: datetime
    requested_end: datetime
    status: HistoricalDatasetStatus
    dataset_checksum: bytes | None
    candle_count: int
    sealed_at: datetime | None


@dataclass(frozen=True, slots=True)
class ImportCheckpointRecord:
    """One restartable import cursor."""

    checkpoint_id: UUID
    dataset_id: DatasetId
    instrument_reference: InstrumentReference
    next_open_time: datetime
    last_persisted_open_time: datetime | None
    page_count: int
    row_count: int
    state: ImportCheckpointState
    last_error_code: str | None
    lock_version: int


@dataclass(frozen=True, slots=True)
class CandleMatch:
    """Comparison of an incoming candle with canonical storage."""

    candle: CompletedCandle
    kind: CandleMatchKind
    canonical_candle_id: CandleId
    canonical_checksum: bytes


@dataclass(frozen=True, slots=True)
class SourceObservation:
    """Immutable normalised source evidence persisted with the import context."""

    instrument_reference: InstrumentReference
    observed_open_time: datetime | None
    canonical_candle_id: CandleId | None
    outcome: SourceObservationOutcome
    payload: ObservationPayload
    payload_checksum: bytes
    validation_codes: tuple[str, ...]
    job_id: JobId
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class DatasetMembershipRecord:
    """Ordered canonical member used for continuity and checksum calculation."""

    instrument_reference: InstrumentReference
    candle_id: CandleId
    open_timestamp: datetime
    ordinal: int
    canonical_checksum: bytes


class InstrumentRepository(Protocol):
    """Resolve seeded exchange-neutral instruments."""

    def require(self, instrument: InstrumentId) -> InstrumentReference:
        """Return the active seeded instrument or fail closed."""
        ...


class InstrumentRuleVersionRepository(Protocol):
    """Persist immutable public instrument-rule observations."""

    def add_or_get(
        self,
        instrument_reference: InstrumentReference,
        rules: InstrumentRules,
    ) -> UUID:
        """Insert or verify one exact immutable rule version."""
        ...


class CanonicalCandlePersistenceRepository(Protocol):
    """Compare and insert canonical candle facts without overwriting them."""

    def classify(
        self,
        instrument_reference: InstrumentReference,
        candles: tuple[CompletedCandle, ...],
    ) -> tuple[CandleMatch, ...]:
        """Classify each natural candle identity as new, identical or conflicting."""
        ...

    def insert_new(
        self,
        instrument_reference: InstrumentReference,
        matches: tuple[CandleMatch, ...],
        *,
        ingested_at: datetime,
    ) -> None:
        """Insert only matches classified as new."""
        ...


class SourceObservationRepository(Protocol):
    """Append or idempotently reuse source-observation evidence."""

    def add(self, observation: SourceObservation) -> None:
        """Persist one context-scoped observation."""
        ...


class HistoricalDatasetRepository(Protocol):
    """Create, lock and seal reproducible datasets."""

    def add_or_get(
        self,
        *,
        dataset_key: str,
        requested_start: datetime,
        requested_end: datetime,
        interval: CandleInterval,
        created_at: datetime,
    ) -> HistoricalDatasetRecord:
        """Create a building dataset or verify its existing immutable scope."""
        ...

    def get(self, dataset_id: DatasetId) -> HistoricalDatasetRecord:
        """Read a dataset without acquiring a long-lived lock."""
        ...

    def get_for_update(self, dataset_id: DatasetId) -> HistoricalDatasetRecord:
        """Lock and return a dataset for a short state transition."""
        ...

    def seal(
        self,
        dataset_id: DatasetId,
        *,
        checksum: bytes,
        candle_count: int,
        sealed_at: datetime,
    ) -> HistoricalDatasetRecord:
        """Atomically set the terminal immutable sealed identity."""
        ...


class DatasetMembershipRepository(Protocol):
    """Persist and read ordered historical dataset membership."""

    def add(
        self,
        dataset_id: DatasetId,
        instrument_reference: InstrumentReference,
        matches: tuple[CandleMatch, ...],
        *,
        dataset_start: datetime,
        added_at: datetime,
    ) -> int:
        """Insert missing memberships and return their inserted count."""
        ...

    def list_ordered(self, dataset_id: DatasetId) -> tuple[DatasetMembershipRecord, ...]:
        """Return all members ordered by instrument and ordinal."""
        ...


class ImportCheckpointRepository(Protocol):
    """Own the exact per-instrument restart cursor."""

    def add_or_get(
        self,
        dataset_id: DatasetId,
        instrument_reference: InstrumentReference,
        *,
        requested_start: datetime,
        updated_at: datetime,
    ) -> ImportCheckpointRecord:
        """Create or verify the initial cursor."""
        ...

    def get(
        self,
        dataset_id: DatasetId,
        instrument_reference: InstrumentReference,
    ) -> ImportCheckpointRecord:
        """Read the current cursor without retaining a database lock."""
        ...

    def get_for_update(
        self,
        dataset_id: DatasetId,
        instrument_reference: InstrumentReference,
    ) -> ImportCheckpointRecord:
        """Lock the cursor for one page transaction."""
        ...

    def advance(
        self,
        checkpoint: ImportCheckpointRecord,
        *,
        expected_next_open_time: datetime,
        next_open_time: datetime,
        last_persisted_open_time: datetime,
        persisted_rows: int,
        complete: bool,
        updated_at: datetime,
    ) -> ImportCheckpointRecord:
        """Advance only from the fetched cursor after page persistence succeeds."""
        ...

    def pause(
        self,
        checkpoint: ImportCheckpointRecord,
        *,
        expected_next_open_time: datetime,
        error_code: str,
        updated_at: datetime,
    ) -> ImportCheckpointRecord:
        """Keep the exact cursor while recording a blocking validation result."""
        ...

    def list_for_dataset(self, dataset_id: DatasetId) -> tuple[ImportCheckpointRecord, ...]:
        """Return all instrument cursors in canonical instrument order."""
        ...


class MarketDataImportUnitOfWork(Protocol):
    """Repository bundle sharing one explicit page transaction."""

    instruments: InstrumentRepository
    instrument_rules: InstrumentRuleVersionRepository
    candles: CanonicalCandlePersistenceRepository
    observations: SourceObservationRepository
    datasets: HistoricalDatasetRepository
    memberships: DatasetMembershipRepository
    checkpoints: ImportCheckpointRepository

    def __enter__(self) -> Self:
        """Begin one explicit transaction."""
        ...

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Commit a successful unit or roll it back completely."""
        ...


class MarketDataImportUnitOfWorkFactory(Protocol):
    """Create one fresh import unit of work per short transaction."""

    def __call__(self) -> MarketDataImportUnitOfWork:
        """Return an unopened unit of work."""
        ...


__all__ = [
    "CandleMatch",
    "CandleMatchKind",
    "CanonicalCandlePersistenceRepository",
    "DatasetMembershipRecord",
    "DatasetMembershipRepository",
    "HistoricalDatasetRecord",
    "HistoricalDatasetRepository",
    "HistoricalDatasetStatus",
    "ImportCheckpointRecord",
    "ImportCheckpointRepository",
    "ImportCheckpointState",
    "InstrumentReference",
    "InstrumentRepository",
    "InstrumentRuleVersionRepository",
    "MarketDataImportUnitOfWork",
    "MarketDataImportUnitOfWorkFactory",
    "ObservationPayload",
    "SourceObservation",
    "SourceObservationOutcome",
    "SourceObservationRepository",
]
