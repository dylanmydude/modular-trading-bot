"""Version-one lifecycle states and operational result models."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from app.domain.models.market_data import InstrumentId
from app.domain.value_objects.identifiers import (
    JobId,
    PortfolioId,
    ReportId,
    RunId,
    SessionId,
)
from app.domain.value_objects.time import CandleInterval, ensure_utc


class BacktestRunStatus(StrEnum):
    """Backtest lifecycle states."""

    CREATED = "created"
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PaperSessionStatus(StrEnum):
    """Explicitly controlled paper-session lifecycle states."""

    CREATED = "created"
    START_REQUESTED = "start_requested"
    RUNNING = "running"
    PAUSE_REQUESTED = "pause_requested"
    PAUSED = "paused"
    STOP_REQUESTED = "stop_requested"
    STOPPED = "stopped"
    FAILED = "failed"


class JobStatus(StrEnum):
    """Database-backed job lifecycle states."""

    QUEUED = "queued"
    CLAIMED = "claimed"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class StrategyReadinessState(StrEnum):
    """Instrument-level strategy eligibility states."""

    WARMING_UP = "warming_up"
    READY = "ready"
    HALTED = "halted"
    DATA_INVALID = "data_invalid"


class TradeWorkflowState(StrEnum):
    """Fill-aware instrument workflow states."""

    FLAT = "flat"
    ENTRY_PROPOSED = "entry_proposed"
    ENTRY_PENDING = "entry_pending"
    POSITION_OPEN = "position_open"
    EXIT_PROPOSED = "exit_proposed"
    EXIT_PENDING = "exit_pending"


class ProcessingPhase(StrEnum):
    """Distinct phases at a shared candle boundary timestamp."""

    CLOSE = "close"
    OPEN = "open"


class KillSwitchStatus(StrEnum):
    """Durable kill-switch state."""

    INACTIVE = "inactive"
    ACTIVE = "active"
    RESET_REQUESTED = "reset_requested"


class ReconciliationStatus(StrEnum):
    """Projection reconciliation outcome."""

    MATCHED = "matched"
    MISMATCH = "mismatch"


class ReportFormat(StrEnum):
    """Supported version-one report formats."""

    JSON = "json"
    CSV = "csv"
    STATIC_HTML = "static_html"


@dataclass(frozen=True, slots=True)
class ProcessingCheckpoint:
    """Close/open-aware processing cursor."""

    context_id: RunId | SessionId
    instrument: InstrumentId
    interval: CandleInterval
    boundary_timestamp: datetime
    phase: ProcessingPhase
    payload_checksum: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.context_id, RunId | SessionId):
            raise TypeError("context_id must be a RunId or SessionId")
        ensure_utc(self.boundary_timestamp, "boundary timestamp")
        if len(self.payload_checksum) != 32:
            raise ValueError("payload checksum must contain 32 bytes")


@dataclass(frozen=True, slots=True)
class KillSwitchState:
    """Current durable safety state derived from events."""

    portfolio_id: PortfolioId
    status: KillSwitchStatus
    reason: str | None
    changed_at: datetime

    def __post_init__(self) -> None:
        ensure_utc(self.changed_at, "kill-switch change timestamp")
        if self.status is KillSwitchStatus.ACTIVE and not self.reason:
            raise ValueError("an active kill switch requires a reason")


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    """Immutable summary returned by reconciliation."""

    portfolio_id: PortfolioId
    status: ReconciliationStatus
    discrepancy_codes: tuple[str, ...]
    checked_at: datetime

    def __post_init__(self) -> None:
        ensure_utc(self.checked_at, "reconciliation timestamp")
        if self.status is ReconciliationStatus.MATCHED and self.discrepancy_codes:
            raise ValueError("a matched result cannot contain discrepancies")
        if self.status is ReconciliationStatus.MISMATCH and not self.discrepancy_codes:
            raise ValueError("a mismatch requires at least one discrepancy")


@dataclass(frozen=True, slots=True)
class Job:
    """Background-job read model without queue implementation."""

    job_id: JobId
    job_type: str
    unique_job_key: str
    status: JobStatus
    attempts: int
    maximum_attempts: int

    def __post_init__(self) -> None:
        if not self.job_type or not self.unique_job_key:
            raise ValueError("job type and unique key must be non-empty")
        if self.attempts < 0 or self.maximum_attempts < 1 or self.attempts > self.maximum_attempts:
            raise ValueError("job attempt counts are invalid")


@dataclass(frozen=True, slots=True)
class ReportArtifact:
    """Deterministic report result reference."""

    report_id: ReportId
    run_id: RunId
    report_format: ReportFormat
    checksum: bytes
    artefact_reference: str

    def __post_init__(self) -> None:
        if len(self.checksum) != 32:
            raise ValueError("report checksum must contain 32 bytes")
        if not self.artefact_reference:
            raise ValueError("artefact reference must be non-empty")
