"""Transaction-owning committed management inspection service."""

from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from sqlalchemy import func, select

from app.infrastructure.database.mappings.contexts_jobs import PaperPortfolioRow
from app.infrastructure.database.mappings.operations_audit_reporting import (
    KillSwitchEventRow,
    ReconciliationRunRow,
)
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.kill_switch import SqlAlchemyKillSwitchRepository
from app.infrastructure.repositories.management import SqlAlchemyManagementReadRepository
from app.infrastructure.repositories.reconciliation import SqlAlchemyReconciliationRepository


class ManagementResourceNotFoundError(RuntimeError):
    """Raised without persistence details when an inspected resource is absent."""


class ManagementQueryService:
    """Expose committed read models while keeping SQLAlchemy out of API handlers."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    def configuration(self, configuration_id: UUID) -> dict[str, object]:
        return self._required(lambda repo: repo.configuration(configuration_id))

    def dataset(self, dataset_id: UUID) -> dict[str, object]:
        return self._required(lambda repo: repo.dataset(dataset_id))

    def dataset_by_key(self, dataset_key: str) -> dict[str, object]:
        return self._required(lambda repo: repo.dataset_by_key(dataset_key))

    def job(self, job_id: UUID) -> dict[str, object]:
        return self._required(lambda repo: repo.job(job_id))

    def backtest(self, run_id: UUID) -> dict[str, object]:
        return self._required(lambda repo: repo.backtest(run_id))

    def paper_session(self, session_id: UUID) -> dict[str, object]:
        return self._required(lambda repo: repo.paper_session(session_id))

    def report(self, report_id: UUID) -> dict[str, object]:
        return self._required(lambda repo: repo.report(report_id))

    def reports(self, run_id: UUID, *, limit: int, offset: int) -> dict[str, object]:
        return self._list(
            lambda repo: repo.reports(run_id, limit=limit, offset=offset), limit, offset
        )

    def balances(self, portfolio_id: UUID, *, limit: int, offset: int) -> dict[str, object]:
        return self._list(
            lambda repo: repo.balances(portfolio_id, limit=limit, offset=offset), limit, offset
        )

    def positions(self, portfolio_id: UUID, *, limit: int, offset: int) -> dict[str, object]:
        return self._list(
            lambda repo: repo.positions(portfolio_id, limit=limit, offset=offset), limit, offset
        )

    def evaluations(self, run_id: UUID, *, limit: int, offset: int) -> dict[str, object]:
        return self._list(
            lambda repo: repo.evaluations(run_id, limit=limit, offset=offset), limit, offset
        )

    def intents(self, run_id: UUID, *, limit: int, offset: int) -> dict[str, object]:
        return self._list(
            lambda repo: repo.intents(run_id, limit=limit, offset=offset), limit, offset
        )

    def risk_decisions(self, run_id: UUID, *, limit: int, offset: int) -> dict[str, object]:
        return self._list(
            lambda repo: repo.risk_decisions(run_id, limit=limit, offset=offset), limit, offset
        )

    def orders(self, run_id: UUID, *, limit: int, offset: int) -> dict[str, object]:
        return self._list(
            lambda repo: repo.orders(run_id, limit=limit, offset=offset), limit, offset
        )

    def fills(self, run_id: UUID, *, limit: int, offset: int) -> dict[str, object]:
        return self._list(
            lambda repo: repo.fills(run_id, limit=limit, offset=offset), limit, offset
        )

    def reconciliation(
        self, portfolio_id: UUID, *, run_id: UUID | None = None
    ) -> dict[str, object]:
        with self._session_factory() as session:
            repo = SqlAlchemyReconciliationRepository(session)
            row = (
                repo.latest(portfolio_id)
                if run_id is None
                else session.get(ReconciliationRunRow, run_id)
            )
            if row is None or row.portfolio_id != portfolio_id:
                raise ManagementResourceNotFoundError("reconciliation does not exist")
            findings = repo.discrepancies(row.id)
            return {
                "reconciliation_run_id": str(row.id),
                "portfolio_id": str(portfolio_id),
                "status": row.status,
                "trigger_type": row.trigger_type,
                "ledger_cut": row.ledger_cut_sequence,
                "discrepancies": [
                    {
                        "code": item.discrepancy_key.split(":", 1)[0],
                        "entity_type": item.entity_type,
                        "entity_id": None if item.entity_id is None else str(item.entity_id),
                        "field": item.field_name,
                        "expected": item.expected_value,
                        "observed": item.observed_value,
                        "status": item.status,
                    }
                    for item in findings
                ],
            }

    def kill_switch(self, portfolio_id: UUID) -> dict[str, object]:
        with self._session_factory() as session:
            portfolio = session.get(PaperPortfolioRow, portfolio_id)
            if portfolio is None:
                raise ManagementResourceNotFoundError("portfolio does not exist")
            kill = SqlAlchemyKillSwitchRepository(session)
            last = kill.last_event(portfolio_id)
            activation = kill.active_activation(portfolio_id)
            active = portfolio.kill_switch_active or activation is not None
            return {
                "portfolio_id": str(portfolio_id),
                "active": active,
                "last_event_id": None if last is None else str(last.id),
                "event_type": None if last is None else last.event_type,
                "reason_code": None if last is None else last.reason_code,
                "reason": None if last is None else last.reason,
                "source": None if last is None else last.source,
                "occurred_at": None if last is None else last.occurred_at.isoformat(),
                "activation_event_id": None if activation is None else str(activation.id),
                "activation_reason_code": (
                    None if activation is None else activation.reason_code
                ),
                "activation_reason": None if activation is None else activation.reason,
                "activation_source": None if activation is None else activation.source,
                "activated_at": (
                    None if activation is None else activation.occurred_at.isoformat()
                ),
            }

    def safety_metrics(self) -> dict[str, int]:
        """Read committed safety totals shared by API, worker and paper processes."""
        with self._session_factory() as session:
            return {
                "reconciliation_runs_total": int(
                    session.scalar(select(func.count(ReconciliationRunRow.id))) or 0
                ),
                "reconciliation_mismatches_total": int(
                    session.scalar(
                        select(func.count(ReconciliationRunRow.id)).where(
                            ReconciliationRunRow.status == "MISMATCH"
                        )
                    )
                    or 0
                ),
                "reconciliation_repairs_total": int(
                    session.scalar(
                        select(func.count(ReconciliationRunRow.id)).where(
                            ReconciliationRunRow.trigger_type == "MISMATCH_RECHECK",
                            ReconciliationRunRow.status == "MATCHED",
                        )
                    )
                    or 0
                ),
                "kill_switch_events_total": int(
                    session.scalar(select(func.count(KillSwitchEventRow.id))) or 0
                ),
                "kill_switch_activations_total": int(
                    session.scalar(
                        select(func.count(KillSwitchEventRow.id)).where(
                            KillSwitchEventRow.event_type == "ACTIVATED"
                        )
                    )
                    or 0
                ),
            }

    def _required(
        self,
        read: Callable[[SqlAlchemyManagementReadRepository], dict[str, object] | None],
    ) -> dict[str, object]:
        with self._session_factory() as session:
            record = read(SqlAlchemyManagementReadRepository(session))
        if record is None:
            raise ManagementResourceNotFoundError("management resource does not exist")
        return record

    def _list(
        self,
        read: Callable[[SqlAlchemyManagementReadRepository], list[dict[str, object]]],
        limit: int,
        offset: int,
    ) -> dict[str, object]:
        with self._session_factory() as session:
            items = read(SqlAlchemyManagementReadRepository(session))
        return {"items": items, "limit": limit, "offset": offset}


__all__ = ["ManagementQueryService", "ManagementResourceNotFoundError"]
