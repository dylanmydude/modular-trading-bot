"""Typed identities and audit trace for the authoritative close/open loop."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from uuid import UUID

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.state import ProcessingPhase
from app.domain.value_objects.identifiers import (
    ApprovedIntentId,
    CandleId,
    IntentId,
    ProcessingCheckpointId,
    ProcessingGuardId,
    RunId,
    SessionId,
    TradingContextId,
    trading_context_key,
)
from app.domain.value_objects.time import ensure_utc

CLOSE_GUARD_NAMESPACE = UUID("ea3b4ba0-5d5d-5a67-b183-933976bde4d1")
OPEN_GUARD_NAMESPACE = UUID("bb8ec0a9-7cb7-5ac9-80fa-5e9d3da2e257")
CHECKPOINT_NAMESPACE = UUID("49e505bb-4fb7-572b-9870-8ad388c53a47")
APPROVED_INTENT_NAMESPACE = UUID("86ffdd12-041b-5f7f-b44e-6259f01eddbd")


class EventLoopStep(StrEnum):
    """Observable ordering points in the authoritative boundary sequence."""

    CANDLE_CLOSED = "01_CANDLE_CLOSED"
    COMPLETED_CANDLE_EMITTED = "02_COMPLETED_CANDLE_EMITTED"
    CONTINUITY_VALIDATED = "03_CONTINUITY_VALIDATED"
    INDICATORS_UPDATED = "04_INDICATORS_UPDATED"
    HOLDING_CANDLE_COUNTED = "05_HOLDING_CANDLE_COUNTED"
    RISK_EXITS_EVALUATED = "06_RISK_EXITS_EVALUATED"
    ORDINARY_EXITS_EVALUATED = "07_ORDINARY_EXITS_EVALUATED"
    ENTRIES_EVALUATED = "08_ENTRIES_EVALUATED"
    CLOSE_FACTS_PERSISTED = "09_CLOSE_FACTS_PERSISTED"
    NEXT_OPEN_REACHED = "10_NEXT_OPEN_REACHED"
    EXECUTABLE_OPEN_EMITTED = "11_EXECUTABLE_OPEN_EMITTED"
    DUE_EXITS_EXECUTED = "12_DUE_EXITS_EXECUTED"
    DUE_ENTRY_RISK_RECHECKED = "13_DUE_ENTRY_RISK_RECHECKED"
    DUE_ENTRIES_EXECUTED = "14_DUE_ENTRIES_EXECUTED"
    FILLS_ACCOUNTING_PERSISTED = "15_FILLS_ACCOUNTING_PERSISTED"
    BOUNDARY_CONSISTENCY_VERIFIED = "16_BOUNDARY_CONSISTENCY_VERIFIED"
    OPEN_CHECKPOINT_COMMITTED = "17_OPEN_CHECKPOINT_COMMITTED"
    FUTURE_FIELDS_HIDDEN = "18_FUTURE_FIELDS_HIDDEN"


@dataclass(frozen=True, slots=True)
class EventLoopRecord:
    """One deterministic trace record, useful for audit and tests."""

    step: EventLoopStep
    boundary_timestamp: datetime
    subject: str

    def __post_init__(self) -> None:
        ensure_utc(self.boundary_timestamp, "event-loop boundary")
        if not self.subject:
            raise ValueError("event-loop trace subject must be non-empty")


class EventLoopTrace:
    """Append-only in-process ordering evidence for one invocation."""

    def __init__(self) -> None:
        self._records: list[EventLoopRecord] = []

    @property
    def records(self) -> tuple[EventLoopRecord, ...]:
        return tuple(self._records)

    def record(
        self,
        step: EventLoopStep,
        boundary_timestamp: datetime,
        subject: str,
    ) -> None:
        self._records.append(EventLoopRecord(step, boundary_timestamp, subject))


def phase_guard_id(
    *,
    context_id: TradingContextId | None = None,
    run_id: RunId | None = None,
    phase: ProcessingPhase,
    instrument: str,
    boundary_open_time: datetime,
) -> ProcessingGuardId:
    """Derive separate stable close and open guard identifiers."""
    resolved_context = _resolve_context(context_id=context_id, run_id=run_id)
    checked = ensure_utc(boundary_open_time, "guard boundary")
    namespace = (
        CLOSE_GUARD_NAMESPACE if phase is ProcessingPhase.CLOSE else OPEN_GUARD_NAMESPACE
    )
    key = "|".join(
        (
            trading_context_key(resolved_context),
            instrument,
            checked.isoformat(),
            phase.value,
        )
    )
    return ProcessingGuardId.from_stable_key(namespace, key)


def checkpoint_id(
    *,
    context_id: TradingContextId | None = None,
    run_id: RunId | None = None,
    instrument: str,
) -> ProcessingCheckpointId:
    """Derive the stable per-context, per-instrument checkpoint identity."""
    resolved_context = _resolve_context(context_id=context_id, run_id=run_id)
    return ProcessingCheckpointId.from_stable_key(
        CHECKPOINT_NAMESPACE,
        f"{trading_context_key(resolved_context)}|{instrument}|15m",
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
        raise TypeError("processing identity requires a RunId or SessionId")
    return resolved


def approved_intent_id(
    *, proposed_intent_id: IntentId, decision_checksum: bytes
) -> ApprovedIntentId:
    """Identify the approved value separately from its immutable proposal."""
    if len(decision_checksum) != 32:
        raise ValueError("approved-intent decision checksum must contain 32 bytes")
    return ApprovedIntentId.from_stable_key(
        APPROVED_INTENT_NAMESPACE,
        f"{proposed_intent_id}|{decision_checksum.hex()}",
    )


def close_payload_checksum(
    *, candle_id: CandleId, event: CompletedCandleEvent
) -> bytes:
    """Hash every field legitimately visible at a completed close."""
    payload = {
        "candle_id": str(candle_id),
        "close": _decimal(event.close),
        "close_timestamp": _utc(event.close_timestamp),
        "high": _decimal(event.high),
        "instrument": str(event.instrument),
        "interval": event.interval.value,
        "low": _decimal(event.low),
        "open": _decimal(event.open),
        "open_timestamp": _utc(event.open_timestamp),
        "source_identity": event.source_identity,
        "validation_status": event.validation_status.value,
        "volume": _decimal(event.volume),
    }
    return _checksum(payload)


def open_payload_checksum(event: ExecutableOpenEvent) -> bytes:
    """Hash only the six permitted executable-open fields."""
    payload = {
        "executable_reference_open_price": _decimal(
            event.executable_reference_open_price
        ),
        "instrument": str(event.instrument),
        "interval": event.interval.value,
        "observation_timestamp": _utc(event.observation_timestamp),
        "opening_timestamp": _utc(event.opening_timestamp),
        "source_identity": event.source_identity,
    }
    return _checksum(payload)


def processing_state_checksum(*parts: bytes | str | int) -> bytes:
    """Hash ordered recovery facts for a processing checkpoint."""
    values = [
        value.hex() if isinstance(value, bytes) else str(value)
        for value in parts
    ]
    return sha256("\x1f".join(values).encode("utf-8")).digest()


def _checksum(payload: dict[str, str]) -> bytes:
    encoded = json.dumps(
        payload,
        allow_nan=False,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return sha256(encoded).digest()


def _decimal(value: Decimal) -> str:
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def _utc(value: datetime) -> str:
    checked = ensure_utc(value, "event timestamp")
    return checked.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


__all__ = [
    "EventLoopRecord",
    "EventLoopStep",
    "EventLoopTrace",
    "approved_intent_id",
    "checkpoint_id",
    "close_payload_checksum",
    "open_payload_checksum",
    "phase_guard_id",
    "processing_state_checksum",
]
