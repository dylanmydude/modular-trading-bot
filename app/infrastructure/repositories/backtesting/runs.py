"""Backtest identity, opening portfolio and monotonic run lifecycle."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.domain.models.state import BacktestRunStatus
from app.domain.value_objects.identifiers import (
    AuditEventId,
    ConfigurationId,
    PortfolioId,
    RunId,
)
from app.domain.value_objects.money import ensure_positive_decimal
from app.domain.value_objects.time import ensure_utc
from app.infrastructure.database.mappings.contexts_jobs import (
    BacktestRunRow,
    PaperPortfolioRow,
)
from app.infrastructure.database.mappings.market_data import HistoricalDatasetRow
from app.infrastructure.database.mappings.operations_audit_reporting import AuditEventRow
from app.infrastructure.database.mappings.reference_configuration import InstrumentRow
from app.infrastructure.repositories.backtesting.application_events import (
    SqlAlchemyApplicationEventRepository,
)
from app.infrastructure.repositories.backtesting.configuration import (
    BacktestRuntimeConfiguration,
)
from app.infrastructure.repositories.backtesting.processing import (
    SqlAlchemyProcessingRepository,
)
from app.infrastructure.repositories.portfolio.balances import SqlAlchemyBalanceRepository
from app.infrastructure.repositories.portfolio.ledger import SqlAlchemyLedgerRepository
from app.portfolio.ledger import opening_deposit_group

RUN_NAMESPACE = UUID("24ffc42a-68bc-5c48-9dfa-588360b26d78")
PORTFOLIO_NAMESPACE = UUID("36845c88-692a-5ca5-9763-a5a67d7fef28")
AUDIT_NAMESPACE = UUID("dff49420-2770-5e7f-b20a-aa21138168fc")
CORRELATION_NAMESPACE = UUID("c5f38d76-9185-5c33-af97-45161682b602")


class BacktestRunPersistenceError(RuntimeError):
    """Raised when run identity or lifecycle evidence is inconsistent."""


@dataclass(frozen=True, slots=True)
class BacktestRunRecord:
    """Reproducible run identity and mutable lifecycle projection."""

    run_id: RunId
    run_key: str
    configuration_id: ConfigurationId
    strategy_definition_id: UUID
    dataset_id: UUID
    portfolio_id: PortfolioId
    status: BacktestRunStatus
    started_at: datetime | None
    completed_at: datetime | None
    result_checksum: bytes | None


class SqlAlchemyBacktestRunRepository:
    """Create once and advance a backtest through monotonic lifecycle states."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self._events = SqlAlchemyApplicationEventRepository(session)

    def add_or_get(
        self,
        *,
        run_key: str,
        configuration: BacktestRuntimeConfiguration,
        opening_quote_balance: Decimal,
        created_at: datetime,
    ) -> BacktestRunRecord:
        if not run_key.strip():
            raise ValueError("run key must be non-empty")
        opening = ensure_positive_decimal(
            opening_quote_balance,
            "backtest opening balance",
        )
        now = ensure_utc(created_at, "backtest creation time")
        if configuration.dataset_id is None:
            raise BacktestRunPersistenceError("backtest run requires a dataset")
        dataset = self._session.get(
            HistoricalDatasetRow,
            configuration.dataset_id.value,
        )
        if dataset is None or dataset.status != "SEALED" or dataset.dataset_checksum is None:
            raise BacktestRunPersistenceError("backtest run requires a sealed dataset")
        run_id = RunId.from_stable_key(RUN_NAMESPACE, run_key)
        portfolio_id = PortfolioId.from_stable_key(PORTFOLIO_NAMESPACE, run_key)
        self._session.execute(
            insert(PaperPortfolioRow)
            .values(
                id=portfolio_id.value,
                portfolio_key=f"backtest:{run_key}",
                portfolio_kind="BACKTEST",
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
        if portfolio is None or portfolio.portfolio_key != f"backtest:{run_key}":
            raise BacktestRunPersistenceError("backtest portfolio identity conflicts")
        self._session.execute(
            insert(BacktestRunRow)
            .values(
                id=run_id.value,
                run_key=run_key,
                configuration_snapshot_id=configuration.configuration_id.value,
                strategy_definition_id=configuration.strategy_definition_id,
                historical_dataset_id=configuration.dataset_id.value,
                portfolio_id=portfolio_id.value,
                status="CREATED",
                started_at=None,
                completed_at=None,
                failure_code=None,
                failure_summary=None,
                result_checksum=None,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=(BacktestRunRow.run_key,))
        )
        row = self._session.scalar(
            select(BacktestRunRow).where(BacktestRunRow.run_key == run_key)
        )
        if row is None or any(
            (
                row.id != run_id.value,
                row.configuration_snapshot_id != configuration.configuration_id.value,
                row.strategy_definition_id != configuration.strategy_definition_id,
                row.historical_dataset_id != configuration.dataset_id.value,
                row.portfolio_id != portfolio_id.value,
            )
        ):
            raise BacktestRunPersistenceError("run key has different immutable inputs")

        audit_id = AuditEventId.from_stable_key(AUDIT_NAMESPACE, run_key)
        correlation_id = uuid5(CORRELATION_NAMESPACE, run_key)
        self._add_opening_audit(
            audit_id=audit_id,
            run_key=run_key,
            portfolio_id=portfolio_id,
            amount=opening,
            correlation_id=correlation_id,
            occurred_at=now,
        )
        ledger_group = opening_deposit_group(
            portfolio_id=portfolio_id,
            quote_asset="USDT",
            amount=opening,
            audit_event_id=audit_id,
            idempotency_key=f"backtest-opening:{run_key}",
            occurred_at=now,
        )
        ledger = SqlAlchemyLedgerRepository(self._session).add_group(ledger_group)
        SqlAlchemyBalanceRepository(self._session).apply_entries(
            portfolio_id=portfolio_id,
            entries=ledger.entries,
            updated_at=now,
        )
        processing = SqlAlchemyProcessingRepository(self._session)
        for instrument in configuration.instrument_rules:
            instrument_row = self._session.scalar(
                select(InstrumentRow).where(
                    InstrumentRow.canonical_symbol == str(instrument.instrument)
                )
            )
            if instrument_row is None:
                raise BacktestRunPersistenceError("configured instrument does not exist")
            processing.add_initial_checkpoint(
                run_id=run_id,
                instrument_persistence_id=instrument_row.id,
                instrument=instrument.instrument,
                first_open_time=dataset.requested_start,
                created_at=now,
            )
        self._events.add_or_get(
            event_type="BACKTEST_RUN_CREATED",
            aggregate_type="BACKTEST_RUN",
            aggregate_id=run_id.value,
            aggregate_version=1,
            run_id=run_id,
            configuration_id=configuration.configuration_id,
            correlation_id=correlation_id,
            causation_id=audit_id.value,
            payload={
                "dataset_id": str(configuration.dataset_id),
                "portfolio_id": str(portfolio_id),
                "opening_quote_balance": format(opening, "f"),
            },
            occurred_at=now,
        )
        return self._record(row)

    def get(self, run_id: RunId, *, for_update: bool = False) -> BacktestRunRecord:
        statement = select(BacktestRunRow).where(BacktestRunRow.id == run_id.value)
        if for_update:
            statement = statement.with_for_update()
        row = self._session.scalar(statement)
        if row is None:
            raise BacktestRunPersistenceError("backtest run does not exist")
        return self._record(row)

    def get_by_key(self, run_key: str) -> BacktestRunRecord | None:
        row = self._session.scalar(
            select(BacktestRunRow).where(BacktestRunRow.run_key == run_key)
        )
        return None if row is None else self._record(row)

    def start(self, run_id: RunId, *, started_at: datetime) -> BacktestRunRecord:
        now = ensure_utc(started_at, "backtest start time")
        row = self._lock(run_id)
        if row.status == "COMPLETED":
            return self._record(row)
        if row.status not in {"CREATED", "QUEUED", "RUNNING"}:
            raise BacktestRunPersistenceError(f"run cannot start from {row.status}")
        if row.status != "RUNNING":
            row.status = "RUNNING"
            row.started_at = now
            row.updated_at = now
            portfolio = self._session.get(PaperPortfolioRow, row.portfolio_id)
            if portfolio is None:
                raise BacktestRunPersistenceError("run portfolio does not exist")
            portfolio.status = "ACTIVE"
            portfolio.updated_at = now
            self._events.add_or_get(
                event_type="BACKTEST_RUN_STARTED",
                aggregate_type="BACKTEST_RUN",
                aggregate_id=run_id.value,
                aggregate_version=2,
                run_id=run_id,
                configuration_id=ConfigurationId(row.configuration_snapshot_id),
                correlation_id=uuid5(CORRELATION_NAMESPACE, row.run_key),
                causation_id=None,
                payload={"status": "RUNNING"},
                occurred_at=now,
            )
        self._session.flush()
        return self._record(row)

    def complete(
        self,
        run_id: RunId,
        *,
        result_checksum: bytes,
        completed_at: datetime,
    ) -> BacktestRunRecord:
        if len(result_checksum) != 32:
            raise ValueError("backtest result checksum must contain 32 bytes")
        now = ensure_utc(completed_at, "backtest completion time")
        row = self._lock(run_id)
        if row.status == "COMPLETED":
            if row.result_checksum != result_checksum:
                raise BacktestRunPersistenceError("completed result checksum conflicts")
            return self._record(row)
        if row.status != "RUNNING":
            raise BacktestRunPersistenceError("only a running backtest may complete")
        row.status = "COMPLETED"
        row.completed_at = now
        row.result_checksum = result_checksum
        row.updated_at = now
        portfolio = self._session.get(PaperPortfolioRow, row.portfolio_id)
        if portfolio is None:
            raise BacktestRunPersistenceError("run portfolio does not exist")
        portfolio.status = "CLOSED"
        portfolio.closed_at = now
        portfolio.updated_at = now
        self._events.add_or_get(
            event_type="BACKTEST_RUN_COMPLETED",
            aggregate_type="BACKTEST_RUN",
            aggregate_id=run_id.value,
            aggregate_version=3,
            run_id=run_id,
            configuration_id=ConfigurationId(row.configuration_snapshot_id),
            correlation_id=uuid5(CORRELATION_NAMESPACE, row.run_key),
            causation_id=None,
            payload={"result_checksum": result_checksum.hex()},
            occurred_at=now,
        )
        self._session.flush()
        return self._record(row)

    def _add_opening_audit(
        self,
        *,
        audit_id: AuditEventId,
        run_key: str,
        portfolio_id: PortfolioId,
        amount: Decimal,
        correlation_id: UUID,
        occurred_at: datetime,
    ) -> None:
        values = {
            "id": audit_id.value,
            "event_type": "BACKTEST_OPENING_DEPOSIT",
            "actor_type": "SERVICE",
            "actor_id": "backtest-run-service",
            "request_id": uuid5(AUDIT_NAMESPACE, f"request:{run_key}"),
            "correlation_id": correlation_id,
            "idempotency_key": f"backtest-opening:{run_key}",
            "target_type": "PORTFOLIO",
            "target_id": portfolio_id.value,
            "outcome": "SUCCEEDED",
            "reason_code": "BACKTEST_OPENING_DEPOSIT_AUTHORISED",
            "before_state": {"USDT": "0"},
            "after_state": {"USDT": format(amount, "f")},
            "metadata_payload": {"run_key": run_key},
            "source_address_hash": None,
            "occurred_at": occurred_at,
        }
        self._session.execute(insert(AuditEventRow).values(**values).on_conflict_do_nothing())
        row = self._session.get(AuditEventRow, audit_id.value)
        if row is None or row.after_state != values["after_state"]:
            raise BacktestRunPersistenceError("opening deposit audit conflicts")

    def _lock(self, run_id: RunId) -> BacktestRunRow:
        row = self._session.scalar(
            select(BacktestRunRow)
            .where(BacktestRunRow.id == run_id.value)
            .with_for_update()
        )
        if row is None:
            raise BacktestRunPersistenceError("backtest run does not exist")
        return row

    @staticmethod
    def _record(row: BacktestRunRow) -> BacktestRunRecord:
        return BacktestRunRecord(
            run_id=RunId(row.id),
            run_key=row.run_key,
            configuration_id=ConfigurationId(row.configuration_snapshot_id),
            strategy_definition_id=row.strategy_definition_id,
            dataset_id=row.historical_dataset_id,
            portfolio_id=PortfolioId(row.portfolio_id),
            status=BacktestRunStatus(row.status.lower()),
            started_at=row.started_at,
            completed_at=row.completed_at,
            result_checksum=row.result_checksum,
        )


__all__ = [
    "BacktestRunPersistenceError",
    "BacktestRunRecord",
    "SqlAlchemyBacktestRunRepository",
]
