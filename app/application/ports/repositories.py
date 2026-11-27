"""Use-case-shaped persistence ports with no infrastructure implementation."""

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.market_data import CompletedCandle, InstrumentId
from app.domain.models.state import ProcessingCheckpoint, ProcessingPhase
from app.domain.value_objects.identifiers import DatasetId, RunId, SessionId
from app.domain.value_objects.time import CandleInterval


class CandleRepository(Protocol):
    """Persist and read canonical completed candles through explicit operations."""

    def add_completed_candles(
        self,
        dataset_id: DatasetId,
        candles: Sequence[CompletedCandle],
    ) -> int:
        """Store validated completed candles idempotently and return the inserted count."""
        ...

    def get_contiguous_completed_candles(
        self,
        dataset_id: DatasetId,
        instrument: InstrumentId,
        interval: CandleInterval,
        start: datetime,
        end: datetime,
    ) -> tuple[CompletedCandle, ...]:
        """Read one chronological completed-candle range."""
        ...

    def get_executable_open_projection(
        self,
        dataset_id: DatasetId,
        instrument: InstrumentId,
        interval: CandleInterval,
        opening_timestamp: datetime,
        observation_timestamp: datetime,
    ) -> ExecutableOpenEvent:
        """Project only permitted open fields from immutable historical storage."""
        ...


class ProcessingCheckpointRepository(Protocol):
    """Guard close and open phases independently for crash-safe processing."""

    def acquire_phase(
        self,
        context_id: RunId | SessionId,
        instrument: InstrumentId,
        interval: CandleInterval,
        boundary_timestamp: datetime,
        phase: ProcessingPhase,
        payload_checksum: bytes,
    ) -> ProcessingCheckpoint:
        """Acquire or return the idempotent phase guard."""
        ...

    def complete_phase(self, checkpoint: ProcessingCheckpoint) -> ProcessingCheckpoint:
        """Commit successful completion of the exact guarded phase."""
        ...
