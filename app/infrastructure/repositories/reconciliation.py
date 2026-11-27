"""Repeatable portfolio evidence reads and append-only reconciliation records."""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from uuid import UUID, uuid5

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.domain.services.reconciliation import (
    BalanceFact,
    CheckpointFact,
    Evidence,
    FillFact,
    Finding,
    GuardFact,
    LedgerFact,
    OrderFact,
    PositionFact,
)
from app.domain.value_objects.identifiers import PortfolioId
from app.infrastructure.database.mappings.accounting import (
    BalanceLedgerEntryRow,
    PortfolioBalanceRow,
    PositionRow,
)
from app.infrastructure.database.mappings.contexts_jobs import (
    BacktestRunRow,
    PaperSessionRow,
    ProcessingCheckpointRow,
)
from app.infrastructure.database.mappings.decisions_execution import (
    FillRow,
    OrderRow,
    ProcessingEventGuardRow,
)
from app.infrastructure.database.mappings.operations_audit_reporting import (
    ReconciliationDiscrepancyRow,
    ReconciliationRunRow,
)
from app.infrastructure.database.mappings.reference_configuration import InstrumentRow
from app.infrastructure.repositories.portfolio.positions import SqlAlchemyPositionRepository

RUN_NAMESPACE = UUID("946493a9-40f7-53be-b637-3a3638e11213")
FINDING_NAMESPACE = UUID("0573d514-5ba0-55fa-943e-c0daa12f94ee")
STORED_DECIMAL_UNIT = Decimal("0.000000000000000001")


def _stored(value: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = 50
        return value.quantize(STORED_DECIMAL_UNIT, rounding=ROUND_HALF_UP)


class SqlAlchemyReconciliationRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def context(self, portfolio_id: UUID) -> tuple[UUID, UUID | None, UUID | None]:
        run = self.session.scalar(
            select(BacktestRunRow).where(BacktestRunRow.portfolio_id == portfolio_id)
        )
        paper = self.session.scalar(
            select(PaperSessionRow)
            .where(PaperSessionRow.portfolio_id == portfolio_id)
            .order_by(PaperSessionRow.created_at.desc())
            .limit(1)
        )
        if (run is None) == (paper is None):
            raise ValueError("portfolio must belong to exactly one run or session")
        if run is not None:
            return run.configuration_snapshot_id, run.id, None
        assert paper is not None
        return paper.configuration_snapshot_id, None, paper.id

    def ledger_cut(self, portfolio_id: UUID) -> int:
        return int(
            self.session.scalar(
                select(func.max(BalanceLedgerEntryRow.ledger_sequence)).where(
                    BalanceLedgerEntryRow.portfolio_id == portfolio_id
                )
            )
            or 0
        )

    def evidence(
        self, portfolio_id: UUID, *, run_id: UUID | None, session_id: UUID | None, cut: int
    ) -> Evidence:
        orders = tuple(
            self.session.scalars(
                select(OrderRow).where(OrderRow.portfolio_id == portfolio_id).order_by(OrderRow.id)
            )
        )
        fills = tuple(
            self.session.scalars(
                select(FillRow).where(FillRow.portfolio_id == portfolio_id).order_by(FillRow.id)
            )
        )
        ledger = tuple(
            self.session.scalars(
                select(BalanceLedgerEntryRow)
                .where(
                    BalanceLedgerEntryRow.portfolio_id == portfolio_id,
                    BalanceLedgerEntryRow.ledger_sequence <= cut,
                )
                .order_by(BalanceLedgerEntryRow.ledger_sequence)
            )
        )
        balances = tuple(
            self.session.scalars(
                select(PortfolioBalanceRow)
                .where(PortfolioBalanceRow.portfolio_id == portfolio_id)
                .order_by(PortfolioBalanceRow.asset_code)
            )
        )
        positions = tuple(
            self.session.scalars(
                select(PositionRow)
                .where(PositionRow.portfolio_id == portfolio_id)
                .order_by(PositionRow.id)
            )
        )
        context_clause = (
            ProcessingCheckpointRow.backtest_run_id == run_id
            if run_id is not None
            else ProcessingCheckpointRow.paper_session_id == session_id
        )
        guard_clause = (
            ProcessingEventGuardRow.backtest_run_id == run_id
            if run_id is not None
            else ProcessingEventGuardRow.paper_session_id == session_id
        )
        checkpoints = tuple(
            self.session.scalars(
                select(ProcessingCheckpointRow)
                .where(context_clause)
                .order_by(ProcessingCheckpointRow.id)
            )
        )
        guards = tuple(
            self.session.scalars(
                select(ProcessingEventGuardRow)
                .where(guard_clause)
                .order_by(ProcessingEventGuardRow.id)
            )
        )
        instrument_rows = tuple(self.session.scalars(select(InstrumentRow)))
        instruments = {row.canonical_symbol: row.id for row in instrument_rows}
        assets_by_instrument = {
            row.id: (row.base_asset, row.quote_asset) for row in instrument_rows
        }
        error: str | None = None
        reconstructed: tuple[PositionFact, ...] | None
        try:
            rebuilt = SqlAlchemyPositionRepository(self.session).reconstruct_from_fills(
                PortfolioId(portfolio_id)
            )
            reconstructed = tuple(
                PositionFact(
                    item.position_id.value,
                    instruments[str(item.instrument)],
                    item.entry_fill_id.value,
                    None if item.exit_fill_id is None else item.exit_fill_id.value,
                    item.status.value.upper(),
                    _stored(item.original_quantity),
                    _stored(item.quantity),
                    _stored(item.average_entry_price),
                    _stored(item.realised_profit_and_loss),
                    _stored(item.fixed_stop_price),
                    _stored(item.fixed_target_price),
                    _stored(item.monetary_risk),
                    item.completed_holding_candles,
                    None
                    if item.last_counted_candle_open_timestamp is None
                    else item.last_counted_candle_open_timestamp.isoformat(),
                )
                for item in rebuilt
            )
        except (ValueError, RuntimeError, KeyError) as exc:
            reconstructed = None
            error = type(exc).__name__
        return Evidence(
            tuple(
                OrderFact(
                    row.id,
                    row.client_order_id,
                    row.status,
                    row.side,
                    row.final_quantity,
                    row.due_open_time.isoformat(),
                    row.instrument_id,
                )
                for row in orders
            ),
            tuple(
                FillFact(
                    row.id,
                    row.order_id,
                    row.side,
                    row.instrument_id,
                    row.quantity,
                    row.notional,
                    row.fee_amount,
                    row.fee_asset,
                    row.fill_price,
                    assets_by_instrument[row.instrument_id][0],
                    assets_by_instrument[row.instrument_id][1],
                )
                for row in fills
            ),
            tuple(
                LedgerFact(
                    row.id,
                    row.ledger_sequence,
                    row.fill_id,
                    row.order_id,
                    row.entry_type,
                    row.asset_code,
                    row.bucket,
                    row.amount,
                    row.idempotency_key,
                )
                for row in ledger
            ),
            tuple(
                BalanceFact(
                    row.asset_code,
                    row.available_amount,
                    row.reserved_amount,
                    row.last_ledger_sequence,
                    row.projection_checksum,
                )
                for row in balances
            ),
            tuple(
                PositionFact(
                    row.id,
                    row.instrument_id,
                    row.entry_fill_id,
                    row.exit_fill_id,
                    row.status,
                    row.opened_quantity,
                    row.quantity,
                    row.average_entry_price,
                    row.realised_pnl,
                    row.fixed_stop_price,
                    row.fixed_target_price,
                    row.initial_monetary_risk,
                    row.holding_candle_count,
                    None
                    if row.last_counted_candle_open_time is None
                    else row.last_counted_candle_open_time.isoformat(),
                )
                for row in positions
            ),
            tuple(
                CheckpointFact(
                    row.id,
                    row.instrument_id,
                    row.current_phase,
                    row.close_processing_status,
                    row.open_processing_status,
                    row.last_close_event_guard_id,
                    row.last_open_event_guard_id,
                    row.next_expected_open_time.isoformat(),
                    None
                    if row.last_completed_boundary is None
                    else row.last_completed_boundary.isoformat(),
                )
                for row in checkpoints
            ),
            tuple(
                GuardFact(
                    row.id,
                    row.instrument_id,
                    row.event_phase,
                    row.status,
                    row.boundary_open_time.isoformat(),
                )
                for row in guards
            ),
            reconstructed,
            error,
            portfolio_id,
        )

    def existing(self, key: str) -> ReconciliationRunRow | None:
        return self.session.scalar(
            select(ReconciliationRunRow).where(ReconciliationRunRow.reconciliation_key == key)
        )

    def record(
        self,
        *,
        key: str,
        portfolio_id: UUID,
        configuration_id: UUID,
        run_id: UUID | None,
        session_id: UUID | None,
        trigger: str,
        cut: int,
        expected_checksum: bytes,
        observed_checksum: bytes,
        findings: tuple[Finding, ...],
        now: datetime,
    ) -> ReconciliationRunRow:
        row = ReconciliationRunRow(
            id=uuid5(RUN_NAMESPACE, key),
            reconciliation_key=key,
            portfolio_id=portfolio_id,
            configuration_snapshot_id=configuration_id,
            backtest_run_id=run_id,
            paper_session_id=session_id,
            trigger_type=trigger,
            status="MATCHED" if not findings else "MISMATCH",
            ledger_cut_sequence=cut,
            expected_checksum=expected_checksum,
            observed_checksum=observed_checksum,
            started_at=now,
            completed_at=now,
            failure_code=None,
            failure_summary=None,
            created_at=now,
            updated_at=now,
        )
        self.session.add(row)
        self.session.flush()
        for finding in findings:
            self.session.add(
                ReconciliationDiscrepancyRow(
                    id=uuid5(FINDING_NAMESPACE, f"{row.id}:{finding.key}"),
                    reconciliation_run_id=row.id,
                    discrepancy_key=finding.key,
                    entity_type=finding.entity_type,
                    entity_id=finding.entity_id,
                    field_name=finding.field,
                    expected_value={"value": finding.expected},
                    observed_value={"value": finding.observed},
                    severity="CRITICAL",
                    status="OPEN",
                    resolution_code=None,
                    resolution_summary=None,
                    resolution_audit_event_id=None,
                    created_at=now,
                    resolved_at=None,
                )
            )
        self.session.flush()
        return row

    def latest(self, portfolio_id: UUID) -> ReconciliationRunRow | None:
        return self.session.scalar(
            select(ReconciliationRunRow)
            .where(ReconciliationRunRow.portfolio_id == portfolio_id)
            .order_by(ReconciliationRunRow.created_at.desc(), ReconciliationRunRow.id.desc())
            .limit(1)
        )

    def discrepancies(self, run_id: UUID) -> tuple[ReconciliationDiscrepancyRow, ...]:
        return tuple(
            self.session.scalars(
                select(ReconciliationDiscrepancyRow)
                .where(ReconciliationDiscrepancyRow.reconciliation_run_id == run_id)
                .order_by(ReconciliationDiscrepancyRow.discrepancy_key)
            )
        )


__all__ = ["SqlAlchemyReconciliationRepository"]
