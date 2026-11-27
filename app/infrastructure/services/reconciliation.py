"""Transaction-owning persisted reconciliation and safe projection repair."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid5

from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.domain.services.reconciliation import (
    Evidence,
    Finding,
    checksum,
    compare,
    expected_balance_facts,
)
from app.domain.value_objects.identifiers import PortfolioId
from app.infrastructure.database.mappings.accounting import PortfolioBalanceRow, PositionRow
from app.infrastructure.database.mappings.operations_audit_reporting import (
    AuditEventRow,
    ReconciliationDiscrepancyRow,
)
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.audit import SqlAlchemyApiAuditRepository
from app.infrastructure.repositories.kill_switch import SqlAlchemyKillSwitchRepository
from app.infrastructure.repositories.portfolio.balances import BALANCE_NAMESPACE
from app.infrastructure.repositories.portfolio.ledger import SqlAlchemyLedgerRepository
from app.infrastructure.repositories.portfolio.positions import SqlAlchemyPositionRepository
from app.infrastructure.repositories.reconciliation import SqlAlchemyReconciliationRepository
from app.infrastructure.services.management import (
    ManagementIdempotencyConflictError,
    ManagementRequestContext,
)
from app.observability.metrics import MetricsRegistry
from app.portfolio.balances import reconstruct_balances

AUDIT_NAMESPACE = UUID("673843c6-643b-565d-b09c-a062fb8dd36a")


@dataclass(frozen=True, slots=True)
class ReconciliationOutcome:
    run_id: UUID
    portfolio_id: UUID
    status: str
    ledger_cut: int
    findings: tuple[Finding, ...]
    repaired: bool = False


class ReconciliationService:
    def __init__(
        self, session_factory: SessionFactory, *, metrics: MetricsRegistry | None = None
    ) -> None:
        self.session_factory = session_factory
        self.metrics = metrics

    def reconcile(
        self,
        *,
        portfolio_id: UUID,
        trigger: str,
        key: str,
        allow_projection_repair: bool = False,
        request_context: ManagementRequestContext | None = None,
        request_checksum: str | None = None,
    ) -> ReconciliationOutcome:
        if trigger not in {"STARTUP", "BOUNDARY", "FINAL", "MANUAL", "MISMATCH_RECHECK"}:
            raise ValueError("unsupported reconciliation trigger")
        with self.session_factory() as session, session.begin():
            if isinstance(session.bind, Engine):
                session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            kill = SqlAlchemyKillSwitchRepository(session)
            portfolio = kill.lock_portfolio(portfolio_id)
            repo = SqlAlchemyReconciliationRepository(session)
            api_audit = SqlAlchemyApiAuditRepository(session)
            if request_context is not None:
                prior = api_audit.find(
                    event_type="RECONCILIATION_TRIGGERED",
                    actor_id=request_context.actor.actor_id,
                    idempotency_key=request_context.idempotency_key,
                )
                if prior is not None:
                    if (
                        prior.request_checksum != request_checksum
                        or prior.target_id != portfolio_id
                    ):
                        raise ManagementIdempotencyConflictError("idempotency key conflicts")
                    original = repo.existing(key)
                    previous = repo.existing(f"{key}:recheck") or original
                    if previous is None:
                        raise RuntimeError("reconciliation audit has no matching run")
                    return ReconciliationOutcome(
                        previous.id,
                        portfolio_id,
                        previous.status,
                        previous.ledger_cut_sequence,
                        self._findings(repo, original.id if original is not None else previous.id),
                        previous.reconciliation_key.endswith(":recheck"),
                    )
            existing = repo.existing(key)
            if existing is not None:
                repaired_row = repo.existing(f"{key}:recheck")
                if repaired_row is not None:
                    return ReconciliationOutcome(
                        repaired_row.id,
                        portfolio_id,
                        repaired_row.status,
                        repaired_row.ledger_cut_sequence,
                        self._findings(repo, existing.id),
                        True,
                    )
                return ReconciliationOutcome(
                    existing.id,
                    portfolio_id,
                    existing.status,
                    existing.ledger_cut_sequence,
                    tuple(self._findings(repo, existing.id)),
                )
            configuration_id, run_id, paper_id = repo.context(portfolio_id)
            cut = repo.ledger_cut(portfolio_id)
            evidence = repo.evidence(portfolio_id, run_id=run_id, session_id=paper_id, cut=cut)
            findings = compare(evidence)
            last_kill_event = kill.last_event(portfolio_id)
            event_active = (
                last_kill_event is not None and last_kill_event.event_type != "RESET_APPROVED"
            )
            if portfolio.kill_switch_active != event_active:
                findings = (
                    *findings,
                    Finding(
                        "KILL_CACHE_MISMATCH",
                        "PORTFOLIO",
                        portfolio_id,
                        "kill_switch_active",
                        str(event_active),
                        str(portfolio.kill_switch_active),
                        repairable=event_active and not portfolio.kill_switch_active,
                    ),
                )
            expected = checksum(
                {
                    "trading": self._expected_evidence(evidence),
                    "kill_switch_active": event_active,
                }
            )
            observed = (
                expected
                if not findings
                else checksum(
                    {
                        "trading": evidence,
                        "kill_switch_active": portfolio.kill_switch_active,
                    }
                )
            )
            now = datetime.now(UTC)
            row = repo.record(
                key=key,
                portfolio_id=portfolio_id,
                configuration_id=configuration_id,
                run_id=run_id,
                session_id=paper_id,
                trigger=trigger,
                cut=cut,
                expected_checksum=expected,
                observed_checksum=observed,
                findings=findings,
                now=now,
            )
            repaired = False
            if findings and allow_projection_repair and all(item.repairable for item in findings):
                try:
                    with session.begin_nested():
                        self._repair(session, portfolio_id, row.id, evidence, findings, now)
                        rechecked = repo.evidence(
                            portfolio_id, run_id=run_id, session_id=paper_id, cut=cut
                        )
                        if compare(rechecked) or portfolio.kill_switch_active != event_active:
                            raise ValueError("projection rebuild did not reconcile")
                except (RuntimeError, ValueError, SQLAlchemyError):
                    repaired = False
                else:
                    repaired = True
                    matched_checksum = checksum(
                        {
                            "trading": self._expected_evidence(rechecked),
                            "kill_switch_active": event_active,
                        }
                    )
                    row = repo.record(
                        key=f"{key}:recheck",
                        portfolio_id=portfolio_id,
                        configuration_id=configuration_id,
                        run_id=run_id,
                        session_id=paper_id,
                        trigger="MISMATCH_RECHECK",
                        cut=cut,
                        expected_checksum=matched_checksum,
                        observed_checksum=matched_checksum,
                        findings=(),
                        now=datetime.now(UTC),
                    )
            if findings and not repaired:
                automatic_audit_id = uuid5(AUDIT_NAMESPACE, f"mismatch:{row.id}")
                session.add(
                    AuditEventRow(
                        id=automatic_audit_id,
                        event_type="RECONCILIATION_MISMATCH",
                        actor_type="SYSTEM",
                        actor_id="reconciliation",
                        request_id=automatic_audit_id,
                        correlation_id=row.id,
                        idempotency_key=f"reconciliation-mismatch:{row.id}",
                        target_type="PORTFOLIO",
                        target_id=portfolio_id,
                        outcome="SUCCEEDED",
                        reason_code="RECONCILIATION_MISMATCH",
                        before_state=None,
                        after_state={"finding_count": len(findings)},
                        metadata_payload=None,
                        source_address_hash=None,
                        occurred_at=now,
                    )
                )
                session.flush()
                if not portfolio.kill_switch_active and not event_active:
                    kill.activate(
                        portfolio=portfolio,
                        source="RECONCILIATION",
                        reason_code="RECONCILIATION_MISMATCH",
                        reason="Portfolio reconciliation found material uncertainty.",
                        actor_type="SYSTEM",
                        actor_id="reconciliation",
                        audit_id=automatic_audit_id,
                        now=now,
                        key=f"reconciliation:{row.id}",
                        details={
                            "reconciliation_run_id": str(row.id),
                            "finding_count": len(findings),
                        },
                    )
            if request_context is not None:
                if request_checksum is None:
                    raise ValueError("manual reconciliation requires a request checksum")
                api_audit.add_success(
                    event_type="RECONCILIATION_TRIGGERED",
                    actor_id=request_context.actor.actor_id,
                    request_id=request_context.request_id,
                    correlation_id=request_context.correlation_id,
                    idempotency_key=request_context.idempotency_key,
                    target_type="PORTFOLIO",
                    target_id=portfolio_id,
                    request_checksum=request_checksum,
                    after_state={"reconciliation_run_id": str(row.id), "status": row.status},
                    occurred_at=now,
                )
            if self.metrics is not None:
                self.metrics.increment("reconciliation_runs_total")
                if findings:
                    self.metrics.increment("reconciliation_mismatches_total")
                if repaired:
                    self.metrics.increment("reconciliation_repairs_total")
            return ReconciliationOutcome(row.id, portfolio_id, row.status, cut, findings, repaired)

    @staticmethod
    def _expected_evidence(evidence: Evidence) -> object:
        return {
            "orders": evidence.orders,
            "fills": evidence.fills,
            "ledger": evidence.ledger,
            "balances": expected_balance_facts(evidence),
            "positions": evidence.reconstructed_positions,
            "checkpoints": evidence.checkpoints,
            "guards": evidence.guards,
        }

    @staticmethod
    def _findings(repo: SqlAlchemyReconciliationRepository, run_id: UUID) -> tuple[Finding, ...]:
        return tuple(
            Finding(
                row.discrepancy_key.split(":", 1)[0],
                row.entity_type,
                row.entity_id,
                row.field_name,
                str(row.expected_value.get("value")),
                str(row.observed_value.get("value")),
            )
            for row in repo.discrepancies(run_id)
        )

    @staticmethod
    def _repair(
        session: Session,
        portfolio_id: UUID,
        run_id: UUID,
        evidence: Evidence,
        findings: tuple[Finding, ...],
        now: datetime,
    ) -> None:
        """Rebuild tested projections from immutable ledger, fills and kill events."""
        audit_id = uuid5(AUDIT_NAMESPACE, f"projection-repair:{run_id}")
        session.add(
            AuditEventRow(
                id=audit_id,
                event_type="PROJECTION_REBUILT",
                actor_type="SYSTEM",
                actor_id="reconciliation",
                request_id=audit_id,
                correlation_id=run_id,
                idempotency_key=f"projection-repair:{run_id}",
                target_type="PORTFOLIO",
                target_id=portfolio_id,
                outcome="SUCCEEDED",
                reason_code="AUTHORITATIVE_REBUILD",
                before_state=None,
                after_state={"findings": [item.key for item in findings]},
                metadata_payload=None,
                source_address_hash=None,
                occurred_at=now,
            )
        )
        session.flush()
        if any(item.code in {"BALANCE_PROJECTION", "BALANCE_CHECKSUM"} for item in findings):
            ledger = SqlAlchemyLedgerRepository(session).list_for_portfolio(
                PortfolioId(portfolio_id)
            )
            balances = reconstruct_balances(portfolio_id=PortfolioId(portfolio_id), entries=ledger)
            for balance in balances:
                if balance.projection_checksum is None:
                    raise RuntimeError("rebuilt balance checksum is missing")
                row_id = uuid5(BALANCE_NAMESPACE, f"{portfolio_id}:{balance.asset}")
                row = session.scalar(
                    select(PortfolioBalanceRow)
                    .where(
                        PortfolioBalanceRow.portfolio_id == portfolio_id,
                        PortfolioBalanceRow.asset_code == balance.asset,
                    )
                    .with_for_update()
                )
                if row is None:
                    row = PortfolioBalanceRow(
                        id=row_id,
                        portfolio_id=portfolio_id,
                        asset_code=balance.asset,
                        available_amount=balance.available,
                        reserved_amount=balance.reserved,
                        last_ledger_sequence=balance.last_ledger_sequence,
                        projection_checksum=balance.projection_checksum,
                        updated_at=now,
                    )
                    session.add(row)
                else:
                    row.available_amount = balance.available
                    row.reserved_amount = balance.reserved
                    row.last_ledger_sequence = balance.last_ledger_sequence
                    row.projection_checksum = balance.projection_checksum
                    row.updated_at = now
        if any(item.code == "POSITION_PROJECTION" for item in findings):
            rebuilt = SqlAlchemyPositionRepository(session).reconstruct_from_fills(
                PortfolioId(portfolio_id)
            )
            for item in rebuilt:
                position_row = session.get(PositionRow, item.position_id.value)
                if position_row is None:
                    raise RuntimeError("missing position projection requires explicit review")
                position_row.exit_fill_id = (
                    None if item.exit_fill_id is None else item.exit_fill_id.value
                )
                position_row.quantity = item.quantity
                position_row.holding_candle_count = item.completed_holding_candles
                position_row.last_counted_candle_open_time = item.last_counted_candle_open_timestamp
                position_row.status = item.status.value.upper()
                position_row.closed_at = item.closed_at
                position_row.realised_pnl = item.realised_profit_and_loss
                if item.closed_at is not None:
                    position_row.unrealised_pnl = item.unrealised_profit_and_loss
                    position_row.last_valuation_at = item.closed_at
                position_row.updated_at = now
        if any(item.code == "KILL_CACHE_MISMATCH" for item in findings):
            kill = SqlAlchemyKillSwitchRepository(session)
            kill.restore_active_cache(kill.lock_portfolio(portfolio_id), now=now)
        for finding in findings:
            discrepancy_row = session.scalar(
                select(ReconciliationDiscrepancyRow).where(
                    ReconciliationDiscrepancyRow.reconciliation_run_id == run_id,
                    ReconciliationDiscrepancyRow.discrepancy_key == finding.key,
                )
            )
            if discrepancy_row is None:
                raise RuntimeError("repair finding evidence is missing")
            discrepancy_row.status = "RESOLVED"
            discrepancy_row.resolution_code = "AUTHORITATIVE_PROJECTION_REBUILD"
            discrepancy_row.resolution_summary = "Rebuilt from immutable authoritative records."
            discrepancy_row.resolution_audit_event_id = audit_id
            discrepancy_row.resolved_at = now
        session.flush()


__all__ = ["ReconciliationOutcome", "ReconciliationService"]
