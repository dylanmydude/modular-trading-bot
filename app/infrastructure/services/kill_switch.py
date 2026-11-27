"""Authenticated durable kill-switch lifecycle and reset safety checks."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, or_, select

from app.domain.services.kill_switch import ResetChecks
from app.infrastructure.database.mappings.contexts_jobs import PaperPortfolioRow
from app.infrastructure.database.mappings.decisions_execution import (
    OrderRow,
    ProcessingEventGuardRow,
)
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.audit import SqlAlchemyApiAuditRepository
from app.infrastructure.repositories.kill_switch import (
    KillSwitchStateError,
    SqlAlchemyKillSwitchRepository,
)
from app.infrastructure.repositories.reconciliation import SqlAlchemyReconciliationRepository
from app.infrastructure.services.management import (
    ManagementIdempotencyConflictError,
    ManagementInvalidStateError,
    ManagementMutationResult,
    ManagementRequestContext,
)
from app.infrastructure.services.reconciliation import ReconciliationService
from app.observability.metrics import MetricsRegistry


class KillSwitchService:
    def __init__(
        self, session_factory: SessionFactory, *, metrics: MetricsRegistry | None = None
    ) -> None:
        self.session_factory = session_factory
        self.metrics = metrics

    def activate(
        self,
        portfolio_id: UUID,
        reason_code: str,
        reason: str,
        checksum: str,
        context: ManagementRequestContext,
    ) -> ManagementMutationResult:
        return self._mutate(portfolio_id, "ACTIVATED", reason_code, reason, checksum, context)

    def acknowledge(
        self, portfolio_id: UUID, reason: str, checksum: str, context: ManagementRequestContext
    ) -> ManagementMutationResult:
        return self._mutate(
            portfolio_id, "ACKNOWLEDGED", "OPERATOR_ACKNOWLEDGED", reason, checksum, context
        )

    def request_reset(
        self, portfolio_id: UUID, reason: str, checksum: str, context: ManagementRequestContext
    ) -> ManagementMutationResult:
        return self._mutate(
            portfolio_id, "RESET_REQUESTED", "OPERATOR_RESET_REQUEST", reason, checksum, context
        )

    def reject_reset(
        self, portfolio_id: UUID, reason: str, checksum: str, context: ManagementRequestContext
    ) -> ManagementMutationResult:
        return self._mutate(
            portfolio_id, "RESET_REJECTED", "OPERATOR_RESET_REJECTED", reason, checksum, context
        )

    def approve_reset(
        self, portfolio_id: UUID, reason: str, checksum: str, context: ManagementRequestContext
    ) -> ManagementMutationResult:
        with self.session_factory() as session:
            repo = SqlAlchemyKillSwitchRepository(session)
            last = repo.last_event(portfolio_id)
            if last is None:
                self._record_rejection(
                    portfolio_id, "RESET_APPROVED", checksum, context
                )
                raise ManagementInvalidStateError("no active kill-switch cycle")
            cycle_id = last.activation_cycle_id
        self._reconcile_before_reset(portfolio_id, cycle_id, context)
        return self._mutate(
            portfolio_id, "RESET_APPROVED", "OPERATOR_RESET_APPROVED", reason, checksum, context
        )

    def _reconcile_before_reset(
        self, portfolio_id: UUID, cycle_id: UUID, context: ManagementRequestContext
    ) -> None:
        ReconciliationService(self.session_factory, metrics=self.metrics).reconcile(
            portfolio_id=portfolio_id,
            trigger="MISMATCH_RECHECK",
            key=f"reset:{cycle_id}:{context.idempotency_key}",
        )

    def _mutate(
        self,
        portfolio_id: UUID,
        event_type: str,
        reason_code: str,
        reason: str,
        checksum: str,
        context: ManagementRequestContext,
    ) -> ManagementMutationResult:
        try:
            return self._mutate_transactional(
                portfolio_id, event_type, reason_code, reason, checksum, context
            )
        except ManagementInvalidStateError:
            self._record_rejection(portfolio_id, event_type, checksum, context)
            raise

    def _record_rejection(
        self,
        portfolio_id: UUID,
        event_type: str,
        checksum: str,
        context: ManagementRequestContext,
    ) -> None:
        """Keep an authenticated invalid transition without changing safety state."""
        audit_type = f"KILL_SWITCH_{event_type}"
        with self.session_factory() as session, session.begin():
            audit = SqlAlchemyApiAuditRepository(session)
            prior = audit.find(
                event_type=audit_type,
                actor_id=context.actor.actor_id,
                idempotency_key=context.idempotency_key,
            )
            if prior is not None and (
                prior.request_checksum != checksum or prior.target_id != portfolio_id
            ):
                raise ManagementIdempotencyConflictError("idempotency key conflicts")
            if prior is None:
                audit.add_success(
                    event_type=audit_type,
                    actor_id=context.actor.actor_id,
                    request_id=context.request_id,
                    correlation_id=context.correlation_id,
                    idempotency_key=context.idempotency_key,
                    target_type="PORTFOLIO",
                    target_id=portfolio_id,
                    request_checksum=checksum,
                    after_state={
                        "portfolio_id": str(portfolio_id),
                        "event_type": event_type,
                        "rejected": True,
                        "reason_code": "INVALID_KILL_SWITCH_STATE",
                    },
                    occurred_at=datetime.now(UTC),
                    outcome="REJECTED",
                    reason_code="INVALID_KILL_SWITCH_STATE",
                )

    def _mutate_transactional(
        self,
        portfolio_id: UUID,
        event_type: str,
        reason_code: str,
        reason: str,
        checksum: str,
        context: ManagementRequestContext,
    ) -> ManagementMutationResult:
        audit_type = f"KILL_SWITCH_{event_type}"
        with self.session_factory() as session, session.begin():
            audit = SqlAlchemyApiAuditRepository(session)
            prior = audit.find(
                event_type=audit_type,
                actor_id=context.actor.actor_id,
                idempotency_key=context.idempotency_key,
            )
            if prior is not None:
                if prior.request_checksum != checksum or prior.target_id != portfolio_id:
                    raise ManagementIdempotencyConflictError("idempotency key conflicts")
                if prior.after_state.get("rejected") is True:
                    raise ManagementInvalidStateError("kill-switch action was rejected")
                return ManagementMutationResult(prior.after_state, True)
            now = datetime.now(UTC)
            repo = SqlAlchemyKillSwitchRepository(session)
            try:
                portfolio = repo.lock_portfolio(portfolio_id)
            except KillSwitchStateError as exc:
                raise ManagementInvalidStateError(str(exc)) from exc
            checks: dict[str, bool] = {}
            effective_type = event_type
            if event_type == "RESET_APPROVED":
                checks = self._reset_checks(session, portfolio_id, repo).as_dict()
                if not all(checks.values()):
                    effective_type = "RESET_REJECTED"
                    reason_code = "RESET_SAFETY_FAILED"
                    reason = "Reset safety checks failed."
            record = {
                "portfolio_id": str(portfolio_id),
                "event_type": effective_type,
                "kill_switch_active": effective_type != "RESET_APPROVED",
                "reason_code": reason_code,
                "safety_checks": checks,
            }
            evidence = audit.add_success(
                event_type=audit_type,
                actor_id=context.actor.actor_id,
                request_id=context.request_id,
                correlation_id=context.correlation_id,
                idempotency_key=context.idempotency_key,
                target_type="PORTFOLIO",
                target_id=portfolio_id,
                request_checksum=checksum,
                after_state=record,
                occurred_at=now,
                outcome="REJECTED"
                if effective_type == "RESET_REJECTED" and event_type == "RESET_APPROVED"
                else "SUCCEEDED",
                reason_code="RESET_SAFETY_FAILED"
                if effective_type == "RESET_REJECTED" and event_type == "RESET_APPROVED"
                else None,
            )
            try:
                if effective_type == "ACTIVATED":
                    repo.activate(
                        portfolio=portfolio,
                        source="MANUAL_API",
                        reason_code=reason_code,
                        reason=reason,
                        actor_type="MANAGEMENT_API",
                        actor_id=context.actor.actor_id,
                        audit_id=evidence.audit_id,
                        now=now,
                        key=f"api:{context.actor.actor_id}:{context.idempotency_key}",
                    )
                else:
                    repo.followup(
                        portfolio=portfolio,
                        event_type=effective_type,
                        reason_code=reason_code,
                        reason=reason,
                        actor_id=context.actor.actor_id,
                        audit_id=evidence.audit_id,
                        now=now,
                        checks=checks,
                    )
            except KillSwitchStateError as exc:
                raise ManagementInvalidStateError(str(exc)) from exc
            if self.metrics is not None:
                self.metrics.increment("kill_switch_events_total")
                if effective_type == "ACTIVATED":
                    self.metrics.increment("kill_switch_activations_total")
            return ManagementMutationResult(record, False)

    @staticmethod
    def _reset_checks(
        session: object, portfolio_id: UUID, repo: SqlAlchemyKillSwitchRepository
    ) -> ResetChecks:
        from sqlalchemy.orm import Session

        assert isinstance(session, Session)
        last = repo.last_event(portfolio_id)
        if last is None:
            raise ManagementInvalidStateError("kill-switch evidence is missing")
        cycle = last.activation_cycle_id
        portfolio = session.get(PaperPortfolioRow, portfolio_id)
        request = repo.cycle_event(cycle, "RESET_REQUESTED")
        reconciliation = SqlAlchemyReconciliationRepository(session)
        latest = reconciliation.latest(portfolio_id)
        pending = (
            session.scalar(
                select(func.count(OrderRow.id)).where(
                    OrderRow.portfolio_id == portfolio_id,
                    OrderRow.side == "BUY",
                    OrderRow.status.in_(("PENDING", "DUE")),
                )
            )
            or 0
        )
        _, run_id, paper_id = reconciliation.context(portfolio_id)
        context_clause = (
            ProcessingEventGuardRow.backtest_run_id == run_id
            if run_id is not None
            else ProcessingEventGuardRow.paper_session_id == paper_id
        )
        uncertain = (
            session.scalar(
                select(func.count(ProcessingEventGuardRow.id)).where(
                    context_clause,
                    or_(
                        ProcessingEventGuardRow.status == "FAILED",
                        (ProcessingEventGuardRow.event_phase == "OPEN")
                        & (ProcessingEventGuardRow.status == "PROCESSING"),
                    ),
                )
            )
            or 0
        )
        return ResetChecks(
            active=portfolio is not None and portfolio.kill_switch_active,
            acknowledged=repo.cycle_event(cycle, "ACKNOWLEDGED") is not None,
            requested=request is not None,
            reconciliation_matched=latest is not None
            and latest.status == "MATCHED"
            and request is not None
            and latest.created_at >= request.occurred_at,
            ledger_unchanged=latest is not None
            and latest.ledger_cut_sequence == reconciliation.ledger_cut(portfolio_id),
            no_pending_entries=pending == 0,
            no_open_uncertainty=uncertain == 0,
        )


__all__ = ["KillSwitchService"]
