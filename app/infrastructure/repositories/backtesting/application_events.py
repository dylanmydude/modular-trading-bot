"""Idempotent append-only application-event persistence."""

from datetime import datetime
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.domain.value_objects.identifiers import (
    ConfigurationId,
    RunId,
    SessionId,
    TradingContextId,
)
from app.domain.value_objects.time import ensure_utc
from app.infrastructure.database.mappings.operations_audit_reporting import (
    ApplicationEventRow,
)

APPLICATION_EVENT_NAMESPACE = UUID("2c16bbf8-1e8c-5db1-b57d-bfc98bbd1f9f")


class ApplicationEventConflictError(RuntimeError):
    """Raised when stable event identity has different immutable facts."""


class SqlAlchemyApplicationEventRepository:
    """Append or verify one deterministic domain transition."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add_or_get(
        self,
        *,
        event_type: str,
        aggregate_type: str,
        aggregate_id: UUID,
        aggregate_version: int,
        context_id: TradingContextId | None = None,
        run_id: TradingContextId | None = None,
        configuration_id: ConfigurationId | None,
        correlation_id: UUID,
        causation_id: UUID | None,
        payload: dict[str, object],
        occurred_at: datetime,
    ) -> UUID:
        """Insert one event or checksum-verify its stable replay."""
        if not event_type or not aggregate_type or aggregate_version < 1:
            raise ValueError("application event identity is invalid")
        context = _resolve_context(context_id=context_id, run_id=run_id)
        event_time = ensure_utc(occurred_at, "application event time")
        key = (
            f"{aggregate_type}|{aggregate_id}|{aggregate_version}|"
            f"{event_type}|{causation_id}"
        )
        event_id = uuid5(APPLICATION_EVENT_NAMESPACE, key)
        values = {
            "id": event_id,
            "event_type": event_type,
            "event_schema_version": 1,
            "aggregate_type": aggregate_type,
            "aggregate_id": aggregate_id,
            "aggregate_version": aggregate_version,
            **_context_values(context),
            "configuration_snapshot_id": (
                None if configuration_id is None else configuration_id.value
            ),
            "correlation_id": correlation_id,
            "causation_id": causation_id,
            "payload": payload,
            "occurred_at": event_time,
            "recorded_at": event_time,
        }
        self._session.execute(
            insert(ApplicationEventRow).values(**values).on_conflict_do_nothing()
        )
        row = self._session.scalar(
            select(ApplicationEventRow).where(ApplicationEventRow.id == event_id)
        )
        if row is None or any(
            (
                row.event_type != event_type,
                row.aggregate_type != aggregate_type,
                row.aggregate_id != aggregate_id,
                row.aggregate_version != aggregate_version,
                row.backtest_run_id
                != (context.value if isinstance(context, RunId) else None),
                row.paper_session_id
                != (context.value if isinstance(context, SessionId) else None),
                row.configuration_snapshot_id
                != (None if configuration_id is None else configuration_id.value),
                row.correlation_id != correlation_id,
                row.causation_id != causation_id,
                row.payload != payload,
                row.occurred_at != event_time,
            )
        ):
            raise ApplicationEventConflictError("application event identity conflicts")
        return event_id


def _resolve_context(
    *,
    context_id: TradingContextId | None,
    run_id: TradingContextId | None,
) -> TradingContextId:
    if context_id is not None and run_id is not None:
        raise ValueError("provide context_id or legacy run_id, not both")
    resolved = context_id if context_id is not None else run_id
    if not isinstance(resolved, RunId | SessionId):
        raise TypeError("application event requires a RunId or SessionId")
    return resolved


def _context_values(context_id: TradingContextId) -> dict[str, UUID | None]:
    if isinstance(context_id, RunId):
        return {"backtest_run_id": context_id.value, "paper_session_id": None}
    if isinstance(context_id, SessionId):
        return {"backtest_run_id": None, "paper_session_id": context_id.value}
    raise TypeError("application event requires a RunId or SessionId")


__all__ = [
    "ApplicationEventConflictError",
    "SqlAlchemyApplicationEventRepository",
]
