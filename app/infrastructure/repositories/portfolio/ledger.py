"""Append-only balance-ledger repository."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.value_objects.identifiers import (
    AuditEventId,
    FillId,
    LedgerEntryId,
    LedgerGroupId,
    OrderId,
    PortfolioId,
)
from app.infrastructure.database.mappings.accounting import BalanceLedgerEntryRow
from app.portfolio.ledger import LedgerBucket, LedgerEntry, LedgerEntryType, LedgerGroup


class LedgerPersistenceError(RuntimeError):
    """Raised when an append-only ledger identity conflicts."""


class SqlAlchemyLedgerRepository:
    """Insert complete semantic groups and read authoritative ledger cuts."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add_group(self, group: LedgerGroup) -> LedgerGroup:
        """Append a complete group once or verify the identical existing group."""
        keys = tuple(entry.idempotency_key for entry in group.entries)
        existing = tuple(
            self._session.scalars(
                select(BalanceLedgerEntryRow)
                .where(BalanceLedgerEntryRow.idempotency_key.in_(keys))
                .order_by(BalanceLedgerEntryRow.ledger_sequence)
            )
        )
        if existing:
            if len(existing) != len(group.entries):
                raise LedgerPersistenceError("a partial ledger group already exists")
            restored = LedgerGroup(
                group_id=group.group_id,
                portfolio_id=group.portfolio_id,
                entries=tuple(self._to_domain(row) for row in existing),
            )
            expected = tuple(sorted(group.entries, key=lambda entry: entry.idempotency_key))
            restored_for_check = tuple(
                sorted(restored.entries, key=lambda entry: entry.idempotency_key)
            )
            if not _same_unsequenced_entries(restored_for_check, expected):
                raise LedgerPersistenceError("ledger idempotency key has conflicting facts")
            return restored
        for entry in group.entries:
            self._session.add(
                BalanceLedgerEntryRow(
                    id=entry.entry_id.value,
                    portfolio_id=entry.portfolio_id.value,
                    ledger_group_id=entry.group_id.value,
                    asset_code=entry.asset,
                    bucket=entry.bucket.value.upper(),
                    entry_type=entry.entry_type.value.upper(),
                    amount=entry.amount,
                    order_id=None if entry.order_id is None else entry.order_id.value,
                    fill_id=None if entry.fill_id is None else entry.fill_id.value,
                    reconciliation_run_id=None,
                    audit_event_id=(
                        None if entry.audit_event_id is None else entry.audit_event_id.value
                    ),
                    idempotency_key=entry.idempotency_key,
                    effective_at=entry.effective_at,
                    created_at=entry.created_at,
                    description=entry.description,
                )
            )
        self._session.flush()
        rows = self._session.scalars(
            select(BalanceLedgerEntryRow)
            .where(BalanceLedgerEntryRow.idempotency_key.in_(keys))
            .order_by(BalanceLedgerEntryRow.ledger_sequence)
        )
        return LedgerGroup(
            group_id=group.group_id,
            portfolio_id=group.portfolio_id,
            entries=tuple(self._to_domain(row) for row in rows),
        )

    def list_for_portfolio(self, portfolio_id: PortfolioId) -> tuple[LedgerEntry, ...]:
        rows = self._session.scalars(
            select(BalanceLedgerEntryRow)
            .where(BalanceLedgerEntryRow.portfolio_id == portfolio_id.value)
            .order_by(BalanceLedgerEntryRow.ledger_sequence)
        )
        return tuple(self._to_domain(row) for row in rows)

    def list_for_fill(self, fill_id: FillId) -> tuple[LedgerEntry, ...]:
        rows = self._session.scalars(
            select(BalanceLedgerEntryRow)
            .where(BalanceLedgerEntryRow.fill_id == fill_id.value)
            .order_by(BalanceLedgerEntryRow.ledger_sequence)
        )
        return tuple(self._to_domain(row) for row in rows)

    def contains_any(self, portfolio_id: PortfolioId) -> bool:
        return (
            self._session.scalar(
                select(BalanceLedgerEntryRow.id).where(
                    BalanceLedgerEntryRow.portfolio_id == portfolio_id.value
                )
            )
            is not None
        )

    @staticmethod
    def _to_domain(row: BalanceLedgerEntryRow) -> LedgerEntry:
        return LedgerEntry(
            entry_id=LedgerEntryId(row.id),
            group_id=LedgerGroupId(row.ledger_group_id),
            portfolio_id=PortfolioId(row.portfolio_id),
            asset=row.asset_code,
            bucket=LedgerBucket(row.bucket.lower()),
            entry_type=LedgerEntryType(row.entry_type.lower()),
            amount=row.amount,
            idempotency_key=row.idempotency_key,
            effective_at=row.effective_at,
            created_at=row.created_at,
            description=row.description,
            order_id=None if row.order_id is None else OrderId(row.order_id),
            fill_id=None if row.fill_id is None else FillId(row.fill_id),
            audit_event_id=(
                None if row.audit_event_id is None else AuditEventId(row.audit_event_id)
            ),
            ledger_sequence=row.ledger_sequence,
        )


def _same_unsequenced_entries(
    actual: tuple[LedgerEntry, ...], expected: tuple[LedgerEntry, ...]
) -> bool:
    return all(
        (
            left.entry_id,
            left.group_id,
            left.portfolio_id,
            left.asset,
            left.bucket,
            left.entry_type,
            left.amount,
            left.idempotency_key,
            left.effective_at,
            left.created_at,
            left.description,
            left.order_id,
            left.fill_id,
            left.audit_event_id,
        )
        == (
            right.entry_id,
            right.group_id,
            right.portfolio_id,
            right.asset,
            right.bucket,
            right.entry_type,
            right.amount,
            right.idempotency_key,
            right.effective_at,
            right.created_at,
            right.description,
            right.order_id,
            right.fill_id,
            right.audit_event_id,
        )
        for left, right in zip(actual, expected, strict=True)
    )
