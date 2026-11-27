"""Read-only recovery classification from committed phase and order evidence."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.infrastructure.database.mappings.contexts_jobs import ProcessingCheckpointRow
from app.infrastructure.database.mappings.decisions_execution import (
    ExecutableOpenObservationRow,
    FillRow,
    OrderRow,
    ProcessingEventGuardRow,
)


@dataclass(frozen=True, slots=True)
class RecoveryCursor:
    action: str
    pending_order_ids: tuple[UUID, ...]
    committed_fill_ids: tuple[UUID, ...]
    incomplete_open_guard_ids: tuple[UUID, ...]


class SqlAlchemyRecoveryRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def classify(
        self, *, portfolio_id: UUID, run_id: UUID | None, paper_id: UUID | None
    ) -> RecoveryCursor:
        checkpoints = tuple(
            self.session.scalars(
                select(ProcessingCheckpointRow).where(
                    ProcessingCheckpointRow.backtest_run_id == run_id
                    if run_id is not None
                    else ProcessingCheckpointRow.paper_session_id == paper_id
                )
            )
        )
        pending = tuple(
            self.session.scalars(
                select(OrderRow)
                .where(
                    OrderRow.portfolio_id == portfolio_id, OrderRow.status.in_(("PENDING", "DUE"))
                )
                .order_by(OrderRow.due_open_time, OrderRow.side.desc(), OrderRow.id)
            )
        )
        guards = tuple(
            self.session.scalars(
                select(ProcessingEventGuardRow).where(
                    ProcessingEventGuardRow.backtest_run_id == run_id
                    if run_id is not None
                    else ProcessingEventGuardRow.paper_session_id == paper_id,
                    ProcessingEventGuardRow.event_phase == "OPEN",
                    ProcessingEventGuardRow.status != "COMPLETED",
                )
            )
        )
        fills = tuple(
            self.session.scalars(
                select(FillRow)
                .where(FillRow.portfolio_id == portfolio_id)
                .order_by(FillRow.fill_time, FillRow.id)
            )
        )
        incomplete = tuple(guard.id for guard in guards)
        open_needed = any(item.current_phase == "OPEN" for item in checkpoints)
        committed_without_checkpoint = any(
            fill.instrument_id == guard.instrument_id
            and fill.fill_time == guard.boundary_open_time
            for guard in guards
            for fill in fills
        )
        if committed_without_checkpoint:
            action = "FINISH_OPEN"
        elif open_needed and pending:
            observation = self.session.scalar(
                select(ExecutableOpenObservationRow.id).where(
                    ExecutableOpenObservationRow.backtest_run_id == run_id
                    if run_id is not None
                    else ExecutableOpenObservationRow.paper_session_id == paper_id,
                    ExecutableOpenObservationRow.opening_timestamp == pending[0].due_open_time,
                )
            )
            action = "RESUME_OPEN" if observation is not None else "AWAIT_OPEN_PRICE"
        elif open_needed:
            action = "FINISH_OPEN"
        else:
            action = "RESUME_CLOSE"
        return RecoveryCursor(
            action, tuple(item.id for item in pending), tuple(item.id for item in fills), incomplete
        )


__all__ = ["RecoveryCursor", "SqlAlchemyRecoveryRepository"]
