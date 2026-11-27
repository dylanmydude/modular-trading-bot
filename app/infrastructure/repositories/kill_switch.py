"""Durable append-only kill-switch events and atomic cached state."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid5

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.domain.models.state import KillSwitchState, KillSwitchStatus
from app.domain.value_objects.identifiers import PortfolioId
from app.infrastructure.database.mappings.contexts_jobs import PaperPortfolioRow
from app.infrastructure.database.mappings.decisions_execution import OrderRow
from app.infrastructure.database.mappings.operations_audit_reporting import KillSwitchEventRow

EVENT_NAMESPACE = UUID("d7365a47-9bd1-5795-afd0-ed3773637333")


class KillSwitchStateError(RuntimeError):
    """An unsafe or out-of-order kill-switch transition."""


class SqlAlchemyKillSwitchRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def lock_portfolio(self, portfolio_id: UUID) -> PaperPortfolioRow:
        row = self.session.scalar(
            select(PaperPortfolioRow).where(PaperPortfolioRow.id == portfolio_id).with_for_update()
        )
        if row is None:
            raise KillSwitchStateError("portfolio does not exist")
        return row

    def last_event(self, portfolio_id: UUID) -> KillSwitchEventRow | None:
        return self.session.scalar(
            select(KillSwitchEventRow)
            .where(KillSwitchEventRow.portfolio_id == portfolio_id)
            .order_by(KillSwitchEventRow.event_sequence.desc())
            .limit(1)
        )

    def state(self, portfolio_id: PortfolioId, *, observed_at: datetime) -> KillSwitchState:
        """Derive the conservative state from events and the cached portfolio flag."""
        portfolio = self.session.get(PaperPortfolioRow, portfolio_id.value)
        if portfolio is None:
            raise KillSwitchStateError("portfolio does not exist")
        activation = self.active_activation(portfolio_id.value)
        if portfolio.kill_switch_active or activation is not None:
            return KillSwitchState(
                portfolio_id=portfolio_id,
                status=KillSwitchStatus.ACTIVE,
                reason="portfolio safety halt" if activation is None else activation.reason,
                changed_at=observed_at if activation is None else activation.occurred_at,
            )
        return KillSwitchState(
            portfolio_id=portfolio_id,
            status=KillSwitchStatus.INACTIVE,
            reason=None,
            changed_at=observed_at,
        )

    def cycle_event(self, cycle_id: UUID, event_type: str) -> KillSwitchEventRow | None:
        return self.session.scalar(
            select(KillSwitchEventRow).where(
                KillSwitchEventRow.activation_cycle_id == cycle_id,
                KillSwitchEventRow.event_type == event_type,
            )
        )

    def active_activation(self, portfolio_id: UUID) -> KillSwitchEventRow | None:
        """Return the activation that still controls this portfolio, if any."""
        last = self.last_event(portfolio_id)
        if last is None or last.event_type == "RESET_APPROVED":
            return None
        activation = self.cycle_event(last.activation_cycle_id, "ACTIVATED")
        if activation is None:
            raise KillSwitchStateError("active kill-switch cycle lacks activation evidence")
        return activation

    def activate(
        self,
        *,
        portfolio: PaperPortfolioRow,
        source: str,
        reason_code: str,
        reason: str,
        actor_type: str,
        actor_id: str,
        audit_id: UUID | None,
        now: datetime,
        key: str,
        details: dict[str, object] | None = None,
    ) -> KillSwitchEventRow:
        if portfolio.kill_switch_active or self.active_activation(portfolio.id) is not None:
            raise KillSwitchStateError("kill switch is already active")
        cycle_id = uuid5(EVENT_NAMESPACE, f"cycle:{portfolio.id}:{key}")
        event = self._event(
            portfolio.id,
            cycle_id,
            "ACTIVATED",
            source,
            reason_code,
            reason,
            actor_type,
            actor_id,
            audit_id,
            None,
            now,
            details,
            {},
        )
        self.session.add(event)
        self.session.flush()
        portfolio.kill_switch_active = True
        portfolio.last_kill_switch_event_id = event.id
        portfolio.updated_at = now
        self._cancel_pending_entries(portfolio.id, now)
        self.session.flush()
        return event

    def restore_active_cache(self, portfolio: PaperPortfolioRow, *, now: datetime) -> None:
        """Restore the cached halt from its immutable active event."""
        event = self.last_event(portfolio.id)
        if event is None or event.event_type == "RESET_APPROVED":
            raise KillSwitchStateError("no active kill event can restore the cache")
        portfolio.kill_switch_active = True
        portfolio.last_kill_switch_event_id = event.id
        portfolio.updated_at = now
        self._cancel_pending_entries(portfolio.id, now)
        self.session.flush()

    def _cancel_pending_entries(self, portfolio_id: UUID, now: datetime) -> None:
        self.session.execute(
            update(OrderRow)
            .where(
                OrderRow.portfolio_id == portfolio_id,
                OrderRow.side == "BUY",
                OrderRow.status.in_(("PENDING", "DUE")),
            )
            .values(status="CANCELLED", failure_code="KILL_SWITCH_ACTIVE", status_updated_at=now)
        )

    def followup(
        self,
        *,
        portfolio: PaperPortfolioRow,
        event_type: str,
        reason_code: str,
        reason: str,
        actor_id: str,
        audit_id: UUID,
        now: datetime,
        checks: dict[str, bool] | None = None,
    ) -> KillSwitchEventRow:
        last = self.last_event(portfolio.id)
        if not portfolio.kill_switch_active or last is None:
            raise KillSwitchStateError("kill switch is inactive")
        cycle_id = last.activation_cycle_id
        if self.cycle_event(cycle_id, event_type) is not None:
            raise KillSwitchStateError("kill-switch action already exists for this cycle")
        activation = self.cycle_event(cycle_id, "ACTIVATED")
        if activation is None:
            raise KillSwitchStateError("activation evidence is missing")
        if event_type == "ACKNOWLEDGED":
            if self.cycle_event(cycle_id, "RESET_REQUESTED") is not None:
                raise KillSwitchStateError("acknowledgement must precede reset request")
            related = activation.id
        elif event_type == "RESET_REQUESTED":
            acknowledged = self.cycle_event(cycle_id, "ACKNOWLEDGED")
            if acknowledged is None:
                raise KillSwitchStateError("kill switch must be acknowledged first")
            related = activation.id
        elif event_type in {"RESET_APPROVED", "RESET_REJECTED"}:
            request = self.cycle_event(cycle_id, "RESET_REQUESTED")
            if request is None:
                raise KillSwitchStateError("reset must be requested first")
            related = request.id
        else:
            raise KillSwitchStateError("unsupported kill-switch action")
        event = self._event(
            portfolio.id,
            cycle_id,
            event_type,
            "MANUAL_API",
            reason_code,
            reason,
            "MANAGEMENT_API",
            actor_id,
            audit_id,
            related,
            now,
            None,
            checks or {},
        )
        self.session.add(event)
        self.session.flush()
        portfolio.last_kill_switch_event_id = event.id
        portfolio.updated_at = now
        if event_type == "RESET_APPROVED":
            portfolio.kill_switch_active = False
        self.session.flush()
        return event

    def _event(
        self,
        portfolio_id: UUID,
        cycle_id: UUID,
        event_type: str,
        source: str,
        reason_code: str,
        reason: str,
        actor_type: str,
        actor_id: str,
        audit_id: UUID | None,
        related: UUID | None,
        now: datetime,
        details: dict[str, object] | None,
        checks: dict[str, bool],
    ) -> KillSwitchEventRow:
        return KillSwitchEventRow(
            id=uuid5(EVENT_NAMESPACE, f"{cycle_id}:{event_type}"),
            portfolio_id=portfolio_id,
            paper_session_id=None,
            activation_cycle_id=cycle_id,
            event_type=event_type,
            source=source,
            reason_code=reason_code,
            reason=reason,
            actor_type=actor_type,
            actor_id=actor_id,
            automatic_trigger_details=details,
            safety_check_results=checks,
            related_event_id=related,
            audit_event_id=audit_id,
            occurred_at=now,
            created_at=now,
        )


__all__ = ["KillSwitchStateError", "SqlAlchemyKillSwitchRepository"]
