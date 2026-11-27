"""Sealed historical replay with an open-only future projection."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from app.backtesting.simulated_clock import SimulatedClock
from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.market_data import InstrumentId
from app.domain.value_objects.identifiers import CandleId, DatasetId
from app.domain.value_objects.time import CandleInterval, ensure_utc


@dataclass(frozen=True, slots=True)
class SealedReplayDataset:
    """Immutable replay scope read from a sealed dataset."""

    dataset_id: DatasetId
    requested_start: datetime
    requested_end: datetime
    interval: CandleInterval
    checksum: bytes
    instruments: tuple[InstrumentId, ...]

    def __post_init__(self) -> None:
        ensure_utc(self.requested_start, "replay dataset start")
        ensure_utc(self.requested_end, "replay dataset end")
        if self.requested_end <= self.requested_start:
            raise ValueError("replay dataset end must follow its start")
        if len(self.checksum) != 32:
            raise ValueError("sealed replay dataset checksum must contain 32 bytes")
        if not self.instruments or tuple(sorted(self.instruments, key=str)) != self.instruments:
            raise ValueError("replay instruments must be non-empty canonical order")


@dataclass(frozen=True, slots=True)
class CompletedCloseProjection:
    """One complete candle exposed only after its close boundary."""

    candle_id: CandleId
    instrument_persistence_id: UUID
    event: CompletedCandleEvent
    canonical_checksum: bytes

    def __post_init__(self) -> None:
        if len(self.canonical_checksum) != 32:
            raise ValueError("canonical candle checksum must contain 32 bytes")


@dataclass(frozen=True, slots=True)
class ExecutableOpenProjection:
    """Repository read model intentionally omitting future OHLCV fields."""

    historical_candle_id: CandleId | None
    instrument_persistence_id: UUID
    instrument: InstrumentId
    interval: CandleInterval
    opening_timestamp: datetime
    executable_reference_open_price: Decimal
    source_identity: str
    source_observation_id: UUID | None = None
    observation_timestamp: datetime | None = None

    def __post_init__(self) -> None:
        ensure_utc(self.opening_timestamp, "open projection timestamp")
        if self.observation_timestamp is not None:
            ensure_utc(self.observation_timestamp, "open projection observation")
            if self.observation_timestamp < self.opening_timestamp:
                raise ValueError("open observation cannot precede its boundary")
        if self.executable_reference_open_price <= 0:
            raise ValueError("open projection price must be positive")
        if not self.source_identity:
            raise ValueError("open projection source identity must be non-empty")

    def to_event(self, *, observation_timestamp: datetime) -> ExecutableOpenEvent:
        """Create the six-field executable event without materialising a candle."""
        return ExecutableOpenEvent(
            instrument=self.instrument,
            interval=self.interval,
            opening_timestamp=self.opening_timestamp,
            executable_reference_open_price=self.executable_reference_open_price,
            source_identity=self.source_identity,
            observation_timestamp=observation_timestamp,
        )


@dataclass(frozen=True, slots=True)
class ReplayBoundary:
    """One ordered close phase followed by its same-time next-open phase."""

    timestamp: datetime
    completed_closes: tuple[CompletedCloseProjection, ...]
    executable_opens: tuple[ExecutableOpenProjection, ...]

    def __post_init__(self) -> None:
        ensure_utc(self.timestamp, "replay boundary")
        close_order = tuple(item.event.instrument for item in self.completed_closes)
        open_order = tuple(item.instrument for item in self.executable_opens)
        if close_order != tuple(sorted(close_order, key=str)):
            raise ValueError("close projections must use canonical instrument order")
        if open_order != tuple(sorted(open_order, key=str)):
            raise ValueError("open projections must use canonical instrument order")
        if any(item.event.close_timestamp != self.timestamp for item in self.completed_closes):
            raise ValueError("completed close does not belong to replay boundary")
        if any(item.opening_timestamp != self.timestamp for item in self.executable_opens):
            raise ValueError("executable open does not belong to replay boundary")


class SealedReplayRepository(Protocol):
    """Phase-aware reads over immutable historical dataset membership."""

    def require_sealed(self, dataset_id: DatasetId) -> SealedReplayDataset:
        """Return sealed scope or fail closed."""
        ...

    def completed_close_batch(
        self, dataset_id: DatasetId, boundary_timestamp: datetime
    ) -> tuple[CompletedCloseProjection, ...]:
        """Expose complete candles only for their close boundary."""
        ...

    def executable_open_batch(
        self, dataset_id: DatasetId, opening_timestamp: datetime
    ) -> tuple[ExecutableOpenProjection, ...]:
        """Project open-only values without loading complete candle objects."""
        ...


class ReplayContinuityError(RuntimeError):
    """Raised if purportedly sealed membership has a missing boundary."""


class SealedReplayCursor:
    """Advance a simulated clock through CLOSE then OPEN boundaries."""

    def __init__(
        self,
        *,
        repository: SealedReplayRepository,
        dataset_id: DatasetId,
        clock: SimulatedClock,
    ) -> None:
        self._repository = repository
        self.dataset = repository.require_sealed(dataset_id)
        self._clock = clock
        if clock.now() > self.dataset.requested_start:
            raise ValueError("a new replay cursor cannot start after its dataset")

    def boundaries(self) -> Iterator[ReplayBoundary]:
        """Return phase-aware boundaries while exposing no future complete row."""
        boundary = self.dataset.requested_start + self.dataset.interval.duration
        # The final stored candle may provide an executable open, but its close
        # has no later dataset open at which a newly created order could execute.
        # Stop at the last fully executable close/open pair.
        while boundary < self.dataset.requested_end:
            self._clock.advance_to(boundary)
            closes = self._repository.completed_close_batch(
                self.dataset.dataset_id,
                boundary,
            )
            opens = self._repository.executable_open_batch(
                self.dataset.dataset_id,
                boundary,
            )
            expected = self.dataset.instruments
            close_instruments = tuple(item.event.instrument for item in closes)
            open_instruments = tuple(item.instrument for item in opens)
            if close_instruments != expected or open_instruments != expected:
                raise ReplayContinuityError(
                    "sealed replay boundary does not contain every configured instrument"
                )
            yield ReplayBoundary(
                timestamp=boundary,
                completed_closes=closes,
                executable_opens=opens,
            )
            boundary += self.dataset.interval.duration


__all__ = [
    "CompletedCloseProjection",
    "ExecutableOpenProjection",
    "ReplayBoundary",
    "ReplayContinuityError",
    "SealedReplayCursor",
    "SealedReplayDataset",
    "SealedReplayRepository",
]
