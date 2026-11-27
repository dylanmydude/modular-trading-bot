"""Append-only API mutation audit and idempotency evidence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.infrastructure.database.mappings.operations_audit_reporting import AuditEventRow

API_AUDIT_NAMESPACE = UUID("dd7731f7-0e61-5ce0-b868-e891352c183f")


@dataclass(frozen=True, slots=True)
class ApiAuditRecord:
    """Immutable result evidence used to replay one API mutation."""

    audit_id: UUID
    event_type: str
    actor_id: str
    idempotency_key: str
    target_type: str
    target_id: UUID | None
    request_checksum: str
    after_state: dict[str, object]
    correlation_id: UUID


class SqlAlchemyApiAuditRepository:
    """Use the approved actor/action/key uniqueness as mutation idempotency storage."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def find(
        self, *, event_type: str, actor_id: str, idempotency_key: str
    ) -> ApiAuditRecord | None:
        row = self._session.scalar(
            select(AuditEventRow).where(
                AuditEventRow.actor_type == "MANAGEMENT_API",
                AuditEventRow.actor_id == actor_id,
                AuditEventRow.idempotency_key == idempotency_key,
                AuditEventRow.event_type == event_type,
            )
        )
        return None if row is None else self._record(row)

    def add_success(
        self,
        *,
        event_type: str,
        actor_id: str,
        request_id: UUID,
        correlation_id: UUID,
        idempotency_key: str,
        target_type: str,
        target_id: UUID | None,
        request_checksum: str,
        after_state: dict[str, object],
        occurred_at: datetime,
        outcome: str = "SUCCEEDED",
        reason_code: str | None = None,
    ) -> ApiAuditRecord:
        audit_id = self.identity(
            event_type=event_type,
            actor_id=actor_id,
            idempotency_key=idempotency_key,
        )
        self._session.execute(
            insert(AuditEventRow)
            .values(
                id=audit_id,
                event_type=event_type,
                actor_type="MANAGEMENT_API",
                actor_id=actor_id,
                request_id=request_id,
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
                target_type=target_type,
                target_id=target_id,
                outcome=outcome,
                reason_code=reason_code,
                before_state=None,
                after_state=after_state,
                metadata_payload={"request_checksum": request_checksum},
                source_address_hash=None,
                occurred_at=occurred_at,
            )
            .on_conflict_do_nothing(
                index_elements=(
                    AuditEventRow.actor_type,
                    AuditEventRow.actor_id,
                    AuditEventRow.idempotency_key,
                    AuditEventRow.event_type,
                )
            )
        )
        record = self.find(
            event_type=event_type,
            actor_id=actor_id,
            idempotency_key=idempotency_key,
        )
        if record is None:
            raise RuntimeError("API audit event was not persisted")
        return record

    @staticmethod
    def identity(*, event_type: str, actor_id: str, idempotency_key: str) -> UUID:
        """Return the deterministic management mutation audit identity."""
        return uuid5(
            API_AUDIT_NAMESPACE,
            f"{actor_id}:{event_type}:{idempotency_key}",
        )

    @staticmethod
    def _record(row: AuditEventRow) -> ApiAuditRecord:
        metadata = row.metadata_payload or {}
        checksum = metadata.get("request_checksum")
        if not isinstance(checksum, str) or row.after_state is None:
            raise RuntimeError("API audit event has incomplete idempotency evidence")
        return ApiAuditRecord(
            audit_id=row.id,
            event_type=row.event_type,
            actor_id=row.actor_id,
            idempotency_key=row.idempotency_key,
            target_type=row.target_type,
            target_id=row.target_id,
            request_checksum=checksum,
            after_state=dict(row.after_state),
            correlation_id=row.correlation_id,
        )


__all__ = ["ApiAuditRecord", "SqlAlchemyApiAuditRepository"]
