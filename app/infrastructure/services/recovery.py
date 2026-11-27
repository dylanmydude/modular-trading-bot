"""Reconcile before deterministic CLOSE/OPEN restart coordination."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from app.domain.services.reconciliation import checksum
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.reconciliation import SqlAlchemyReconciliationRepository
from app.infrastructure.repositories.recovery import RecoveryCursor, SqlAlchemyRecoveryRepository
from app.infrastructure.services.reconciliation import ReconciliationService
from app.observability.metrics import MetricsRegistry


class RecoveryUnsafeError(RuntimeError):
    """Recovery cannot prove the persisted portfolio is consistent."""


@dataclass(frozen=True, slots=True)
class RecoveryResult:
    reconciliation_run_id: UUID
    cursor: RecoveryCursor


class RecoveryCoordinator:
    def __init__(
        self, session_factory: SessionFactory, *, metrics: MetricsRegistry | None = None
    ) -> None:
        self.session_factory = session_factory
        self.metrics = metrics

    def recover(self, *, portfolio_id: UUID) -> RecoveryResult:
        with self.session_factory() as session:
            repository = SqlAlchemyReconciliationRepository(session)
            configuration_id, run_id, paper_id = repository.context(portfolio_id)
            ledger_cut = repository.ledger_cut(portfolio_id)
            evidence = repository.evidence(
                portfolio_id, run_id=run_id, session_id=paper_id, cut=ledger_cut
            )
            identity = checksum(
                {
                    "portfolio_id": str(portfolio_id),
                    "trigger": "STARTUP",
                    "configuration_id": str(configuration_id),
                    "context_id": str(run_id or paper_id),
                    "checkpoints": evidence.checkpoints,
                    "fills": evidence.fills,
                    "ledger_cut": ledger_cut,
                    "observed_projections": (evidence.balances, evidence.positions),
                }
            ).hex()
        outcome = ReconciliationService(self.session_factory, metrics=self.metrics).reconcile(
            portfolio_id=portfolio_id,
            trigger="STARTUP",
            key=f"recovery:{identity}",
            allow_projection_repair=True,
        )
        if outcome.status == "MISMATCH" and not outcome.repaired:
            if self.metrics is not None:
                self.metrics.increment("recovery_unsafe_total")
            raise RecoveryUnsafeError("portfolio recovery requires operator review")
        with self.session_factory() as session:
            cursor = SqlAlchemyRecoveryRepository(session).classify(
                portfolio_id=portfolio_id, run_id=run_id, paper_id=paper_id
            )
        if self.metrics is not None:
            self.metrics.increment("recovery_attempts_total")
        return RecoveryResult(outcome.run_id, cursor)


__all__ = ["RecoveryCoordinator", "RecoveryResult", "RecoveryUnsafeError"]
