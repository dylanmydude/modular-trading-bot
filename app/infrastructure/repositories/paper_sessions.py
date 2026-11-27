"""Explicit paper-session lifecycle and opening portfolio persistence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.domain.models.configuration import OperatingMode
from app.domain.models.state import PaperSessionStatus
from app.domain.value_objects.identifiers import (
    AuditEventId,
    ConfigurationId,
    PortfolioId,
    SessionId,
)
from app.domain.value_objects.money import ensure_positive_decimal
from app.domain.value_objects.time import ensure_utc
from app.infrastructure.database.mappings.contexts_jobs import (
    PaperPortfolioRow,
    PaperSessionRow,
)
from app.infrastructure.database.mappings.operations_audit_reporting import AuditEventRow
from app.infrastructure.database.mappings.reference_configuration import InstrumentRow
from app.infrastructure.repositories.backtesting.application_events import (
    SqlAlchemyApplicationEventRepository,
)
from app.infrastructure.repositories.backtesting.configuration import RuntimeConfiguration
from app.infrastructure.repositories.backtesting.processing import (
    SqlAlchemyProcessingRepository,
)
from app.infrastructure.repositories.portfolio.balances import SqlAlchemyBalanceRepository
from app.infrastructure.repositories.portfolio.ledger import SqlAlchemyLedgerRepository
from app.portfolio.ledger import opening_deposit_group

SESSION_NAMESPACE = UUID("84caa6f6-4b46-577c-a1f4-1318848615d3")
PORTFOLIO_NAMESPACE = UUID("54a1b1df-6b54-57a6-9f61-83696b401e90")
OPENING_AUDIT_NAMESPACE = UUID("b880c01d-8d85-5485-8dd7-f61fa10f73d6")
CORRELATION_NAMESPACE = UUID("1c1b7102-f790-5b7f-956c-54e98e438f17")


class PaperSessionPersistenceError(RuntimeError):
    """Raised when a paper-session identity or transition conflicts."""


class PaperSessionActiveError(PaperSessionPersistenceError):
    """Raised when a portfolio already owns an active paper session."""


@dataclass(frozen=True, slots=True)
class PaperSessionRecord:
    """Committed paper-session lifecycle read model."""

    session_id: SessionId
    session_key: str
    configuration_id: ConfigurationId
    strategy_definition_id: UUID
    portfolio_id: PortfolioId
    status: PaperSessionStatus
    start_audit_event_id: UUID | None
    poll_after: datetime | None
    started_at: datetime | None
    stopped_at: datetime | None
    created_at: datetime
    updated_at: datetime


class SqlAlchemyPaperSessionRepository:
    """Create paper portfolios once and enforce explicit lifecycle transitions."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self._events = SqlAlchemyApplicationEventRepository(session)

    def add_or_get(
        self,
        *,
        session_key: str,
        configuration: RuntimeConfiguration,
        opening_quote_balance: Decimal,
        created_at: datetime,
    ) -> PaperSessionRecord:
        key = session_key.strip()
        if not key:
            raise ValueError("paper session key must be non-empty")
        if configuration.effective.mode is not OperatingMode.PAPER:
            raise PaperSessionPersistenceError("paper session requires paper configuration")
        opening = ensure_positive_decimal(
            opening_quote_balance,
            "paper opening balance",
        )
        now = ensure_utc(created_at, "paper session creation time")
        session_id = SessionId.from_stable_key(SESSION_NAMESPACE, key)
        portfolio_id = PortfolioId.from_stable_key(PORTFOLIO_NAMESPACE, key)
        portfolio_key = f"paper:{key}"
        self._session.execute(
            insert(PaperPortfolioRow)
            .values(
                id=portfolio_id.value,
                portfolio_key=portfolio_key,
                portfolio_kind="PAPER",
                quote_asset="USDT",
                status="CREATED",
                kill_switch_active=False,
                last_kill_switch_event_id=None,
                created_at=now,
                updated_at=now,
                closed_at=None,
            )
            .on_conflict_do_nothing(index_elements=(PaperPortfolioRow.portfolio_key,))
        )
        portfolio = self._session.get(PaperPortfolioRow, portfolio_id.value)
        if portfolio is None or any(
            (
                portfolio.portfolio_key != portfolio_key,
                portfolio.portfolio_kind != "PAPER",
            )
        ):
            raise PaperSessionPersistenceError("paper portfolio identity conflicts")
        self._session.execute(
            insert(PaperSessionRow)
            .values(
                id=session_id.value,
                session_key=key,
                configuration_snapshot_id=configuration.configuration_id.value,
                strategy_definition_id=configuration.strategy_definition_id,
                portfolio_id=portfolio_id.value,
                status="CREATED",
                start_audit_event_id=None,
                poll_after=None,
                started_at=None,
                stopped_at=None,
                failure_code=None,
                failure_summary=None,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=(PaperSessionRow.session_key,))
        )
        row = self._session.scalar(
            select(PaperSessionRow).where(PaperSessionRow.session_key == key)
        )
        if row is None or any(
            (
                row.id != session_id.value,
                row.configuration_snapshot_id != configuration.configuration_id.value,
                row.strategy_definition_id != configuration.strategy_definition_id,
                row.portfolio_id != portfolio_id.value,
            )
        ):
            raise PaperSessionPersistenceError(
                "paper session key has different immutable inputs"
            )
        audit_id = self._add_opening_audit(
            session_key=key,
            portfolio_id=portfolio_id,
            amount=opening,
            occurred_at=now,
        )
        ledger = SqlAlchemyLedgerRepository(self._session).add_group(
            opening_deposit_group(
                portfolio_id=portfolio_id,
                quote_asset="USDT",
                amount=opening,
                audit_event_id=audit_id,
                idempotency_key=f"paper-opening:{key}",
                occurred_at=now,
            )
        )
        SqlAlchemyBalanceRepository(self._session).apply_entries(
            portfolio_id=portfolio_id,
            entries=ledger.entries,
            updated_at=now,
        )
        self._events.add_or_get(
            event_type="PAPER_SESSION_CREATED",
            aggregate_type="PAPER_SESSION",
            aggregate_id=session_id.value,
            aggregate_version=1,
            context_id=session_id,
            configuration_id=configuration.configuration_id,
            correlation_id=uuid5(CORRELATION_NAMESPACE, key),
            causation_id=audit_id.value,
            payload={
                "portfolio_id": str(portfolio_id),
                "opening_quote_balance": format(opening, "f"),
            },
            occurred_at=now,
        )
        return self._record(row)

    def get(self, session_id: SessionId, *, for_update: bool = False) -> PaperSessionRecord:
        statement = select(PaperSessionRow).where(PaperSessionRow.id == session_id.value)
        if for_update:
            statement = statement.with_for_update()
        row = self._session.scalar(statement)
        if row is None:
            raise PaperSessionPersistenceError("paper session does not exist")
        return self._record(row)

    def request_start(
        self,
        session_id: SessionId,
        *,
        start_audit_event_id: UUID,
        first_candle_open: datetime,
        poll_after: datetime,
        requested_at: datetime,
        configuration: RuntimeConfiguration,
    ) -> PaperSessionRecord:
        now = ensure_utc(requested_at, "paper start request time")
        first = ensure_utc(first_candle_open, "paper first candle open")
        next_poll = ensure_utc(poll_after, "paper first poll time")
        row = self._lock(session_id)
        if row.status in {"START_REQUESTED", "RUNNING"}:
            if row.start_audit_event_id != start_audit_event_id:
                raise PaperSessionActiveError("paper session already has a start authority")
            return self._record(row)
        if row.status != "CREATED":
            raise PaperSessionPersistenceError(
                f"paper session cannot start from {row.status}"
            )
        active = self._session.scalar(
            select(PaperSessionRow.id).where(
                PaperSessionRow.portfolio_id == row.portfolio_id,
                PaperSessionRow.id != row.id,
                PaperSessionRow.status.in_(
                    ("START_REQUESTED", "RUNNING", "PAUSE_REQUESTED", "STOP_REQUESTED")
                ),
            )
        )
        if active is not None:
            raise PaperSessionActiveError("portfolio already has an active paper session")
        if configuration.configuration_id.value != row.configuration_snapshot_id:
            raise PaperSessionPersistenceError("paper configuration identity conflicts")
        processing = SqlAlchemyProcessingRepository(self._session)
        for rule in configuration.instrument_rules:
            instrument = self._session.scalar(
                select(InstrumentRow).where(
                    InstrumentRow.canonical_symbol == str(rule.instrument)
                )
            )
            if instrument is None:
                raise PaperSessionPersistenceError("paper instrument does not exist")
            processing.add_initial_checkpoint(
                context_id=session_id,
                instrument_persistence_id=instrument.id,
                instrument=rule.instrument,
                first_open_time=first,
                created_at=now,
            )
        row.status = "START_REQUESTED"
        row.start_audit_event_id = start_audit_event_id
        row.poll_after = next_poll
        row.updated_at = now
        self._session.flush()
        return self._record(row)

    def mark_running(self, session_id: SessionId, *, started_at: datetime) -> PaperSessionRecord:
        now = ensure_utc(started_at, "paper session start time")
        row = self._lock(session_id)
        if row.status == "RUNNING":
            return self._record(row)
        if row.status != "START_REQUESTED" or row.start_audit_event_id is None:
            raise PaperSessionPersistenceError("paper session lacks explicit start authority")
        row.status = "RUNNING"
        row.started_at = row.started_at or now
        row.updated_at = now
        portfolio = self._session.get(PaperPortfolioRow, row.portfolio_id)
        if portfolio is None:
            raise PaperSessionPersistenceError("paper portfolio does not exist")
        portfolio.status = "ACTIVE"
        portfolio.updated_at = now
        self._events.add_or_get(
            event_type="PAPER_SESSION_RUNNING",
            aggregate_type="PAPER_SESSION",
            aggregate_id=row.id,
            aggregate_version=2,
            context_id=session_id,
            configuration_id=ConfigurationId(row.configuration_snapshot_id),
            correlation_id=uuid5(CORRELATION_NAMESPACE, row.session_key),
            causation_id=row.start_audit_event_id,
            payload={"status": "RUNNING"},
            occurred_at=now,
        )
        self._session.flush()
        return self._record(row)

    def request_stop(
        self, session_id: SessionId, *, requested_at: datetime
    ) -> PaperSessionRecord:
        now = ensure_utc(requested_at, "paper stop request time")
        row = self._lock(session_id)
        if row.status in {"STOP_REQUESTED", "STOPPED"}:
            return self._record(row)
        if row.status == "CREATED":
            return self._stop_locked(row, stopped_at=now)
        if row.status not in {"START_REQUESTED", "RUNNING", "PAUSE_REQUESTED", "PAUSED"}:
            raise PaperSessionPersistenceError(
                f"paper session cannot stop from {row.status}"
            )
        row.status = "STOP_REQUESTED"
        row.updated_at = now
        self._session.flush()
        return self._record(row)

    def mark_stopped(self, session_id: SessionId, *, stopped_at: datetime) -> PaperSessionRecord:
        now = ensure_utc(stopped_at, "paper session stop time")
        row = self._lock(session_id)
        if row.status == "STOPPED":
            return self._record(row)
        if row.status != "STOP_REQUESTED":
            raise PaperSessionPersistenceError("paper session has no controlled stop request")
        return self._stop_locked(row, stopped_at=now)

    def mark_paused(
        self, session_id: SessionId, *, paused_at: datetime
    ) -> PaperSessionRecord:
        """Pause safely when Phase 15 cannot invent or repair market data."""
        now = ensure_utc(paused_at, "paper session pause time")
        row = self._lock(session_id)
        if row.status == "PAUSED":
            return self._record(row)
        if row.status != "RUNNING":
            raise PaperSessionPersistenceError("only a running session may pause")
        row.status = "PAUSED"
        row.poll_after = None
        row.updated_at = now
        self._session.flush()
        return self._record(row)

    def set_poll_after(
        self, session_id: SessionId, *, poll_after: datetime, updated_at: datetime
    ) -> PaperSessionRecord:
        next_poll = ensure_utc(poll_after, "paper next poll time")
        now = ensure_utc(updated_at, "paper poll update time")
        row = self._lock(session_id)
        if row.status not in {"RUNNING", "STOP_REQUESTED"}:
            raise PaperSessionPersistenceError("paper session is not pollable")
        row.poll_after = next_poll
        row.updated_at = now
        self._session.flush()
        return self._record(row)

    def _stop_locked(self, row: PaperSessionRow, *, stopped_at: datetime) -> PaperSessionRecord:
        row.status = "STOPPED"
        row.stopped_at = stopped_at
        row.poll_after = None
        row.updated_at = stopped_at
        portfolio = self._session.get(PaperPortfolioRow, row.portfolio_id)
        if portfolio is None:
            raise PaperSessionPersistenceError("paper portfolio does not exist")
        portfolio.status = "CLOSED"
        portfolio.closed_at = stopped_at
        portfolio.updated_at = stopped_at
        self._events.add_or_get(
            event_type="PAPER_SESSION_STOPPED",
            aggregate_type="PAPER_SESSION",
            aggregate_id=row.id,
            aggregate_version=3,
            context_id=SessionId(row.id),
            configuration_id=ConfigurationId(row.configuration_snapshot_id),
            correlation_id=uuid5(CORRELATION_NAMESPACE, row.session_key),
            causation_id=None,
            payload={"status": "STOPPED"},
            occurred_at=stopped_at,
        )
        self._session.flush()
        return self._record(row)

    def _add_opening_audit(
        self,
        *,
        session_key: str,
        portfolio_id: PortfolioId,
        amount: Decimal,
        occurred_at: datetime,
    ) -> AuditEventId:
        identity = AuditEventId.from_stable_key(OPENING_AUDIT_NAMESPACE, session_key)
        values = {
            "id": identity.value,
            "event_type": "PAPER_OPENING_DEPOSIT",
            "actor_type": "SERVICE",
            "actor_id": "paper-session-service",
            "request_id": uuid5(OPENING_AUDIT_NAMESPACE, f"request:{session_key}"),
            "correlation_id": uuid5(CORRELATION_NAMESPACE, session_key),
            "idempotency_key": f"paper-opening:{session_key}",
            "target_type": "PORTFOLIO",
            "target_id": portfolio_id.value,
            "outcome": "SUCCEEDED",
            "reason_code": "PAPER_OPENING_DEPOSIT_AUTHORISED",
            "before_state": {"USDT": "0"},
            "after_state": {"USDT": format(amount, "f")},
            "metadata_payload": {"session_key": session_key},
            "source_address_hash": None,
            "occurred_at": occurred_at,
        }
        self._session.execute(
            insert(AuditEventRow).values(**values).on_conflict_do_nothing()
        )
        row = self._session.get(AuditEventRow, identity.value)
        if row is None or row.after_state != values["after_state"]:
            raise PaperSessionPersistenceError("paper opening audit conflicts")
        return identity

    def _lock(self, session_id: SessionId) -> PaperSessionRow:
        row = self._session.scalar(
            select(PaperSessionRow)
            .where(PaperSessionRow.id == session_id.value)
            .with_for_update()
        )
        if row is None:
            raise PaperSessionPersistenceError("paper session does not exist")
        return row

    @staticmethod
    def _record(row: PaperSessionRow) -> PaperSessionRecord:
        return PaperSessionRecord(
            session_id=SessionId(row.id),
            session_key=row.session_key,
            configuration_id=ConfigurationId(row.configuration_snapshot_id),
            strategy_definition_id=row.strategy_definition_id,
            portfolio_id=PortfolioId(row.portfolio_id),
            status=PaperSessionStatus(row.status.lower()),
            start_audit_event_id=row.start_audit_event_id,
            poll_after=row.poll_after,
            started_at=row.started_at,
            stopped_at=row.stopped_at,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


__all__ = [
    "PaperSessionActiveError",
    "PaperSessionPersistenceError",
    "PaperSessionRecord",
    "SqlAlchemyPaperSessionRepository",
]
