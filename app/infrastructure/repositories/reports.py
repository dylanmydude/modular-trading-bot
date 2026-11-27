"""Committed backtest report reads and idempotent artifact persistence."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from enum import StrEnum
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config.models import EffectiveConfiguration
from app.domain.value_objects.identifiers import (
    ConfigurationId,
    DatasetId,
    ReportId,
    RunId,
)
from app.domain.value_objects.time import ensure_utc
from app.infrastructure.database.mappings.accounting import (
    BalanceLedgerEntryRow,
    PortfolioSnapshotRow,
    PositionRow,
)
from app.infrastructure.database.mappings.contexts_jobs import BacktestRunRow
from app.infrastructure.database.mappings.decisions_execution import (
    FillRow,
    IndicatorSnapshotRow,
)
from app.infrastructure.database.mappings.market_data import HistoricalDatasetRow
from app.infrastructure.database.mappings.operations_audit_reporting import (
    ReportArtifactRow,
)
from app.infrastructure.database.mappings.reference_configuration import (
    ConfigurationSnapshotRow,
    InstrumentRow,
    StrategyDefinitionRow,
)
from app.infrastructure.repositories.backtesting.application_events import (
    SqlAlchemyApplicationEventRepository,
)
from app.reporting.artifacts import StoredReportArtifact
from app.reporting.read_models import (
    REPORT_SCHEMA_VERSION,
    BacktestReportInput,
    CompletedTrade,
    EquityObservation,
    ExecutionCostAssumptions,
    MarketInterval,
    ReportFormat,
    ReportMetadata,
    WarmupCoverage,
)

REPORT_NAMESPACE = UUID("330901af-a51d-52ff-a720-730b6272b732")
DECIMAL_PRECISION = 38


class ReportReadError(RuntimeError):
    """Raised when a run is not immutable and complete enough to report."""


class ReportArtifactError(RuntimeError):
    """Raised when one stable artifact identity has conflicting facts."""


class ReportArtifactStatus(StrEnum):
    """Persisted report generation lifecycle."""

    GENERATING = "GENERATING"
    AVAILABLE = "AVAILABLE"
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class ReportArtifactRecord:
    """Typed report_artifacts projection."""

    artifact_id: ReportId
    report_key: str
    run_id: RunId
    configuration_id: ConfigurationId
    report_format: ReportFormat
    status: ReportArtifactStatus
    report_schema_version: int
    created_at: datetime
    completed_at: datetime | None
    storage_uri: str | None
    content_checksum: bytes | None
    content_length_bytes: int | None
    metrics_summary: dict[str, object] | None


class SqlAlchemyCompletedBacktestReportReader:
    """Build one report input strictly from committed Phase 3/10/11 facts."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def load(
        self,
        run_id: RunId,
        *,
        report_created_at: datetime,
    ) -> BacktestReportInput:
        created_at = ensure_utc(report_created_at, "report creation time")
        run = self._session.get(BacktestRunRow, run_id.value)
        if (
            run is None
            or run.status != "COMPLETED"
            or run.result_checksum is None
            or run.completed_at is None
        ):
            raise ReportReadError("reporting requires one completed backtest run")
        dataset = self._session.get(HistoricalDatasetRow, run.historical_dataset_id)
        configuration = self._session.get(
            ConfigurationSnapshotRow,
            run.configuration_snapshot_id,
        )
        strategy = self._session.get(StrategyDefinitionRow, run.strategy_definition_id)
        if (
            dataset is None
            or dataset.status != "SEALED"
            or dataset.dataset_checksum is None
            or configuration is None
            or strategy is None
        ):
            raise ReportReadError("completed run has incomplete immutable inputs")
        effective = EffectiveConfiguration.model_validate(
            configuration.canonical_configuration
        )
        opening_equity = self._opening_equity(run)
        positions = tuple(
            self._session.scalars(
                select(PositionRow)
                .where(PositionRow.portfolio_id == run.portfolio_id)
                .order_by(PositionRow.opened_at, PositionRow.id)
            )
        )
        fills = tuple(
            self._session.scalars(
                select(FillRow)
                .where(FillRow.portfolio_id == run.portfolio_id)
                .order_by(FillRow.fill_time, FillRow.id)
            )
        )
        snapshots = tuple(
            self._session.scalars(
                select(PortfolioSnapshotRow)
                .where(PortfolioSnapshotRow.backtest_run_id == run.id)
                .order_by(
                    PortfolioSnapshotRow.as_of,
                    PortfolioSnapshotRow.last_ledger_sequence,
                    PortfolioSnapshotRow.id,
                )
            )
        )
        completed_trades = self._completed_trades(positions)
        intervals = tuple(
            MarketInterval(
                instrument=self._instrument_symbol(position.instrument_id),
                opened_at=position.opened_at,
                closed_at=position.closed_at,
            )
            for position in positions
        )
        observations = (
            EquityObservation(
                observed_at=dataset.requested_start,
                ledger_sequence=0,
                equity=opening_equity,
                gross_exposure=Decimal(0),
            ),
            *(
                EquityObservation(
                    observed_at=snapshot.as_of,
                    ledger_sequence=snapshot.last_ledger_sequence,
                    equity=snapshot.equity,
                    gross_exposure=snapshot.gross_exposure,
                )
                for snapshot in snapshots
            ),
        )
        with localcontext() as context:
            context.prec = DECIMAL_PRECISION
            ending_equity = (
                snapshots[-1].equity
                if snapshots
                else opening_equity
                + sum(
                    (
                        position.realised_pnl + position.unrealised_pnl
                        for position in positions
                    ),
                    Decimal(0),
                )
            )
            incurred_fees = sum(
                (fill.fee_amount for fill in fills),
                Decimal(0),
            )
            incurred_spread = sum(
                (fill.spread_amount for fill in fills),
                Decimal(0),
            )
            incurred_slippage = sum(
                (fill.slippage_amount for fill in fills),
                Decimal(0),
            )
        execution = effective.execution
        return BacktestReportInput(
            metadata=ReportMetadata(
                run_id=run_id,
                run_key=run.run_key,
                run_result_checksum=run.result_checksum,
                dataset_id=DatasetId(dataset.id),
                dataset_key=dataset.dataset_key,
                dataset_checksum=dataset.dataset_checksum,
                configuration_id=ConfigurationId(configuration.id),
                configuration_checksum=configuration.configuration_checksum,
                strategy_name=strategy.strategy_name,
                strategy_version=strategy.strategy_version,
                software_version=effective.software_version,
                reporting_start=dataset.requested_start,
                reporting_end=dataset.requested_end,
                warmup=self._warmup(run, dataset.requested_start, effective),
                execution_costs=ExecutionCostAssumptions(
                    fee_rate=execution.fee_rate,
                    total_spread_rate=execution.total_spread_rate,
                    adverse_slippage_rate=execution.adverse_slippage_rate,
                    execution_delay_intervals=execution.execution_delay_intervals,
                ),
                report_created_at=created_at,
            ),
            opening_equity=opening_equity,
            ending_equity=ending_equity,
            completed_trades=completed_trades,
            market_intervals=intervals,
            equity_observations=observations,
            incurred_fees=incurred_fees,
            incurred_spread_cost=incurred_spread,
            incurred_slippage_cost=incurred_slippage,
        )

    def _opening_equity(self, run: BacktestRunRow) -> Decimal:
        opening = self._session.scalar(
            select(func.sum(BalanceLedgerEntryRow.amount)).where(
                BalanceLedgerEntryRow.portfolio_id == run.portfolio_id,
                BalanceLedgerEntryRow.entry_type == "DEPOSIT",
                BalanceLedgerEntryRow.asset_code == "USDT",
            )
        )
        if opening is None or opening <= 0:
            raise ReportReadError("completed run has no positive opening equity")
        return opening

    def _completed_trades(
        self,
        positions: tuple[PositionRow, ...],
    ) -> tuple[CompletedTrade, ...]:
        trades: list[CompletedTrade] = []
        for position in positions:
            if position.status != "CLOSED":
                continue
            if position.exit_fill_id is None or position.closed_at is None:
                raise ReportReadError("closed position lacks authoritative exit facts")
            entry = self._session.get(FillRow, position.entry_fill_id)
            exit_fill = self._session.get(FillRow, position.exit_fill_id)
            if entry is None or exit_fill is None:
                raise ReportReadError("closed position references a missing fill")
            quantity = position.opened_quantity
            with localcontext() as context:
                context.prec = DECIMAL_PRECISION
                gross = (exit_fill.fill_price - entry.fill_price) * quantity
            trades.append(
                CompletedTrade(
                    position_id=position.id,
                    instrument=self._instrument_symbol(position.instrument_id),
                    opened_at=position.opened_at,
                    closed_at=position.closed_at,
                    gross_realised_profit_and_loss=gross,
                    net_realised_profit_and_loss=position.realised_pnl,
                    fees=entry.fee_amount + exit_fill.fee_amount,
                    spread_cost=entry.spread_amount + exit_fill.spread_amount,
                    slippage_cost=(
                        entry.slippage_amount + exit_fill.slippage_amount
                    ),
                )
            )
        return tuple(
            sorted(
                trades,
                key=lambda item: (item.closed_at, item.instrument, item.position_id),
            )
        )

    def _instrument_symbol(self, instrument_id: UUID) -> str:
        row = self._session.get(InstrumentRow, instrument_id)
        if row is None:
            raise ReportReadError("reporting fact references a missing instrument")
        return row.canonical_symbol

    def _warmup(
        self,
        run: BacktestRunRow,
        coverage_start: datetime,
        effective: EffectiveConfiguration,
    ) -> WarmupCoverage:
        rows = tuple(
            self._session.scalars(
                select(IndicatorSnapshotRow)
                .where(IndicatorSnapshotRow.backtest_run_id == run.id)
                .order_by(
                    IndicatorSnapshotRow.created_at,
                    IndicatorSnapshotRow.instrument_id,
                )
            )
        )
        first_ready: dict[UUID, datetime] = {}
        for row in rows:
            if row.warmup_status == "READY":
                first_ready.setdefault(row.instrument_id, row.created_at)
        expected_instruments = len(effective.data.instruments)
        completed_at = (
            max(first_ready.values())
            if len(first_ready) == expected_instruments
            else None
        )
        return WarmupCoverage(
            coverage_start=coverage_start,
            completed_at=completed_at,
            completed=completed_at is not None,
            warming_snapshot_count=sum(
                row.warmup_status == "WARMING_UP" for row in rows
            ),
            ready_snapshot_count=sum(row.warmup_status == "READY" for row in rows),
        )


class SqlAlchemyReportArtifactRepository:
    """Claim and finalise one stable report_artifacts logical identity."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def claim(
        self,
        *,
        run_id: RunId,
        report_format: ReportFormat,
        created_at: datetime,
    ) -> ReportArtifactRecord:
        now = ensure_utc(created_at, "report artifact creation")
        run = self._session.get(BacktestRunRow, run_id.value)
        if run is None or run.status != "COMPLETED" or run.result_checksum is None:
            raise ReportReadError("report artifacts require a completed backtest")
        configuration = self._session.get(
            ConfigurationSnapshotRow,
            run.configuration_snapshot_id,
        )
        if configuration is None:
            raise ReportReadError("report artifact configuration is missing")
        report_key = _report_key(
            run_id=run_id,
            configuration_checksum=configuration.configuration_checksum,
            report_format=report_format,
        )
        artifact_id = ReportId.from_stable_key(REPORT_NAMESPACE, report_key)
        family_created_at = self._session.scalar(
            select(func.min(ReportArtifactRow.created_at)).where(
                ReportArtifactRow.backtest_run_id == run.id,
                ReportArtifactRow.configuration_snapshot_id == configuration.id,
                ReportArtifactRow.report_schema_version == REPORT_SCHEMA_VERSION,
            )
        )
        logical_created_at = family_created_at or now
        self._session.execute(
            insert(ReportArtifactRow)
            .values(
                id=artifact_id.value,
                report_key=report_key,
                backtest_run_id=run.id,
                configuration_snapshot_id=configuration.id,
                generation_job_id=None,
                format=report_format.value,
                status=ReportArtifactStatus.GENERATING.value,
                storage_uri=None,
                content_checksum=None,
                content_length_bytes=None,
                report_schema_version=REPORT_SCHEMA_VERSION,
                metrics_summary=None,
                failure_code=None,
                failure_summary=None,
                created_at=logical_created_at,
                completed_at=None,
            )
            .on_conflict_do_nothing()
        )
        row = self._session.scalar(
            select(ReportArtifactRow)
            .where(ReportArtifactRow.report_key == report_key)
            .with_for_update()
        )
        if row is None or any(
            (
                row.id != artifact_id.value,
                row.backtest_run_id != run.id,
                row.configuration_snapshot_id != configuration.id,
                row.format != report_format.value,
                row.report_schema_version != REPORT_SCHEMA_VERSION,
            )
        ):
            raise ReportArtifactError("report artifact identity conflicts")
        record = self._record(row)
        if record.status is ReportArtifactStatus.FAILED:
            raise ReportArtifactError("failed report artifact is terminal")
        return record

    def finalise(
        self,
        record: ReportArtifactRecord,
        *,
        stored: StoredReportArtifact,
        metrics_summary: dict[str, object],
        completed_at: datetime,
    ) -> ReportArtifactRecord:
        now = ensure_utc(completed_at, "report artifact completion")
        row = self._session.scalar(
            select(ReportArtifactRow)
            .where(ReportArtifactRow.id == record.artifact_id.value)
            .with_for_update()
        )
        if row is None:
            raise ReportArtifactError("report artifact disappeared")
        if row.status == ReportArtifactStatus.AVAILABLE.value:
            available = self._record(row)
            if any(
                (
                    available.storage_uri != stored.storage_uri,
                    available.content_checksum != stored.content_checksum,
                    available.content_length_bytes != stored.content_length_bytes,
                    available.metrics_summary != metrics_summary,
                )
            ):
                raise ReportArtifactError("available report artifact is immutable")
            return available
        if row.status != ReportArtifactStatus.GENERATING.value:
            raise ReportArtifactError("only a generating artifact may be finalised")
        row.status = ReportArtifactStatus.AVAILABLE.value
        row.storage_uri = stored.storage_uri
        row.content_checksum = stored.content_checksum
        row.content_length_bytes = stored.content_length_bytes
        row.metrics_summary = metrics_summary
        row.failure_code = None
        row.failure_summary = None
        row.completed_at = now
        SqlAlchemyApplicationEventRepository(self._session).add_or_get(
            event_type="BACKTEST_REPORT_AVAILABLE",
            aggregate_type="REPORT_ARTIFACT",
            aggregate_id=row.id,
            aggregate_version=1,
            run_id=record.run_id,
            configuration_id=record.configuration_id,
            correlation_id=row.id,
            causation_id=record.run_id.value,
            payload={
                "content_checksum": stored.content_checksum.hex(),
                "content_length_bytes": stored.content_length_bytes,
                "format": record.report_format.value,
                "report_schema_version": REPORT_SCHEMA_VERSION,
                "storage_uri": stored.storage_uri,
            },
            occurred_at=now,
        )
        self._session.flush()
        return self._record(row)

    def fail(
        self,
        record: ReportArtifactRecord,
        *,
        failure_code: str,
        failure_summary: str,
        failed_at: datetime,
    ) -> ReportArtifactRecord:
        """Record a sanitised terminal rendering/storage failure."""
        now = ensure_utc(failed_at, "report artifact failure")
        if not failure_code.strip() or not failure_summary.strip():
            raise ValueError("report failure code and summary must be non-empty")
        row = self._session.scalar(
            select(ReportArtifactRow)
            .where(ReportArtifactRow.id == record.artifact_id.value)
            .with_for_update()
        )
        if row is None:
            raise ReportArtifactError("report artifact disappeared")
        if row.status == ReportArtifactStatus.AVAILABLE.value:
            raise ReportArtifactError("an available report artifact is immutable")
        if row.status == ReportArtifactStatus.FAILED.value:
            failed = self._record(row)
            if (
                row.failure_code != failure_code
                or row.failure_summary != failure_summary
            ):
                raise ReportArtifactError("failed report artifact is immutable")
            return failed
        row.status = ReportArtifactStatus.FAILED.value
        row.failure_code = failure_code
        row.failure_summary = failure_summary
        row.completed_at = now
        self._session.flush()
        return self._record(row)

    @staticmethod
    def _record(row: ReportArtifactRow) -> ReportArtifactRecord:
        return ReportArtifactRecord(
            artifact_id=ReportId(row.id),
            report_key=row.report_key,
            run_id=RunId(row.backtest_run_id),
            configuration_id=ConfigurationId(row.configuration_snapshot_id),
            report_format=ReportFormat(row.format),
            status=ReportArtifactStatus(row.status),
            report_schema_version=row.report_schema_version,
            created_at=row.created_at,
            completed_at=row.completed_at,
            storage_uri=row.storage_uri,
            content_checksum=row.content_checksum,
            content_length_bytes=row.content_length_bytes,
            metrics_summary=row.metrics_summary,
        )


def _report_key(
    *,
    run_id: RunId,
    configuration_checksum: bytes,
    report_format: ReportFormat,
) -> str:
    return "|".join(
        (
            "backtest-report",
            str(run_id),
            report_format.value,
            f"v{REPORT_SCHEMA_VERSION}",
            configuration_checksum.hex(),
        )
    )


__all__ = [
    "ReportArtifactError",
    "ReportArtifactRecord",
    "ReportArtifactStatus",
    "ReportReadError",
    "SqlAlchemyCompletedBacktestReportReader",
    "SqlAlchemyReportArtifactRepository",
]
