"""Canonical immutable inputs and outputs shared by every report format."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from app.domain.value_objects.identifiers import ConfigurationId, DatasetId, RunId
from app.domain.value_objects.time import ensure_utc

REPORT_SCHEMA_VERSION = 1
SIMULATION_NOTICE = (
    "SIMULATED BACKTEST RESULTS - not live trading and not a profitability claim."
)


class ReportFormat(StrEnum):
    """The three immutable Phase 12 output contracts."""

    JSON = "JSON"
    CSV = "CSV"
    STATIC_HTML = "STATIC_HTML"

    @property
    def extension(self) -> str:
        return {
            ReportFormat.JSON: "json",
            ReportFormat.CSV: "csv",
            ReportFormat.STATIC_HTML: "html",
        }[self]

    @property
    def media_type(self) -> str:
        return {
            ReportFormat.JSON: "application/json",
            ReportFormat.CSV: "text/csv",
            ReportFormat.STATIC_HTML: "text/html",
        }[self]


@dataclass(frozen=True, slots=True)
class ExecutionCostAssumptions:
    """Configured simulated execution costs named in the report."""

    fee_rate: Decimal
    total_spread_rate: Decimal
    adverse_slippage_rate: Decimal
    execution_delay_intervals: int


@dataclass(frozen=True, slots=True)
class WarmupCoverage:
    """Observed indicator warm-up evidence over the immutable dataset."""

    coverage_start: datetime
    completed_at: datetime | None
    completed: bool
    warming_snapshot_count: int
    ready_snapshot_count: int

    def __post_init__(self) -> None:
        ensure_utc(self.coverage_start, "warm-up coverage start")
        if self.completed_at is not None:
            ensure_utc(self.completed_at, "warm-up completion")
        if self.warming_snapshot_count < 0 or self.ready_snapshot_count < 0:
            raise ValueError("warm-up counts must be non-negative")
        if self.completed != (self.completed_at is not None):
            raise ValueError("warm-up completion flag and timestamp differ")


@dataclass(frozen=True, slots=True)
class ReportMetadata:
    """Immutable identities, coverage and assumptions for one logical report."""

    run_id: RunId
    run_key: str
    run_result_checksum: bytes
    dataset_id: DatasetId
    dataset_key: str
    dataset_checksum: bytes
    configuration_id: ConfigurationId
    configuration_checksum: bytes
    strategy_name: str
    strategy_version: str
    software_version: str
    reporting_start: datetime
    reporting_end: datetime
    warmup: WarmupCoverage
    execution_costs: ExecutionCostAssumptions
    report_created_at: datetime

    def __post_init__(self) -> None:
        for timestamp, name in (
            (self.reporting_start, "reporting start"),
            (self.reporting_end, "reporting end"),
            (self.report_created_at, "report creation"),
        ):
            ensure_utc(timestamp, name)
        if self.reporting_end <= self.reporting_start:
            raise ValueError("reporting end must follow reporting start")
        for checksum, name in (
            (self.run_result_checksum, "run result"),
            (self.dataset_checksum, "dataset"),
            (self.configuration_checksum, "configuration"),
        ):
            if len(checksum) != 32:
                raise ValueError(f"{name} checksum must contain 32 bytes")
        for text, name in (
            (self.run_key, "run key"),
            (self.dataset_key, "dataset key"),
            (self.strategy_name, "strategy name"),
            (self.strategy_version, "strategy version"),
            (self.software_version, "software version"),
        ):
            if not text.strip():
                raise ValueError(f"{name} must be non-empty")


@dataclass(frozen=True, slots=True)
class CompletedTrade:
    """One authoritative fully closed position and its execution costs."""

    position_id: UUID
    instrument: str
    opened_at: datetime
    closed_at: datetime
    gross_realised_profit_and_loss: Decimal
    net_realised_profit_and_loss: Decimal
    fees: Decimal
    spread_cost: Decimal
    slippage_cost: Decimal

    def __post_init__(self) -> None:
        ensure_utc(self.opened_at, "trade opening")
        ensure_utc(self.closed_at, "trade completion")
        if self.closed_at < self.opened_at:
            raise ValueError("trade completion precedes its opening")
        if not self.instrument.strip():
            raise ValueError("trade instrument must be non-empty")
        if self.fees < 0 or self.spread_cost < 0 or self.slippage_cost < 0:
            raise ValueError("trade costs must be non-negative")


@dataclass(frozen=True, slots=True)
class MarketInterval:
    """One period during which a position was open."""

    instrument: str
    opened_at: datetime
    closed_at: datetime | None

    def __post_init__(self) -> None:
        ensure_utc(self.opened_at, "market interval opening")
        if self.closed_at is not None:
            ensure_utc(self.closed_at, "market interval closure")
            if self.closed_at < self.opened_at:
                raise ValueError("market interval closure precedes opening")


@dataclass(frozen=True, slots=True)
class EquityObservation:
    """Committed equity and exposure at an ordered ledger cut."""

    observed_at: datetime
    ledger_sequence: int
    equity: Decimal
    gross_exposure: Decimal

    def __post_init__(self) -> None:
        ensure_utc(self.observed_at, "equity observation")
        if self.ledger_sequence < 0:
            raise ValueError("ledger sequence must be non-negative")
        if self.equity < 0 or self.gross_exposure < 0:
            raise ValueError("equity and exposure must be non-negative")


@dataclass(frozen=True, slots=True)
class BacktestReportInput:
    """Single committed-state input consumed by every metric and renderer."""

    metadata: ReportMetadata
    opening_equity: Decimal
    ending_equity: Decimal
    completed_trades: tuple[CompletedTrade, ...]
    market_intervals: tuple[MarketInterval, ...]
    equity_observations: tuple[EquityObservation, ...]
    incurred_fees: Decimal
    incurred_spread_cost: Decimal
    incurred_slippage_cost: Decimal

    def __post_init__(self) -> None:
        if self.opening_equity <= 0:
            raise ValueError("report opening equity must be positive")
        if self.ending_equity < 0:
            raise ValueError("report ending equity must be non-negative")
        for value, name in (
            (self.incurred_fees, "incurred fees"),
            (self.incurred_spread_cost, "incurred spread cost"),
            (self.incurred_slippage_cost, "incurred slippage cost"),
        ):
            if value < 0:
                raise ValueError(f"{name} must be non-negative")
        if tuple(
            sorted(
                self.completed_trades,
                key=lambda item: (item.closed_at, item.instrument, item.position_id),
            )
        ) != self.completed_trades:
            raise ValueError("completed trades must use deterministic completion order")
        if tuple(
            sorted(
                self.equity_observations,
                key=lambda item: (item.observed_at, item.ledger_sequence),
            )
        ) != self.equity_observations:
            raise ValueError("equity observations must use ledger-cut order")


@dataclass(frozen=True, slots=True)
class ReportMetrics:
    """Exact canonical Phase 12 metric values."""

    trade_count: int
    reporting_day_count: int
    trades_per_utc_day: tuple[tuple[date, int], ...]
    zero_trade_day_count: int
    zero_trade_day_proportion: Decimal
    longest_zero_trade_day_streak: int
    median_inter_trade_seconds: Decimal | None
    percentile_90_inter_trade_seconds: Decimal | None
    maximum_inter_trade_seconds: Decimal | None
    total_return: Decimal
    annualised_return: Decimal | None
    annualised_return_status: str
    maximum_drawdown_amount: Decimal
    maximum_drawdown_rate: Decimal
    win_rate: Decimal | None
    average_win: Decimal | None
    average_loss: Decimal | None
    expectancy_per_completed_trade: Decimal | None
    profit_factor: Decimal | None
    profit_factor_status: str
    gross_realised_profit_and_loss: Decimal
    net_realised_profit_and_loss: Decimal
    fees: Decimal
    spread_cost: Decimal
    slippage_cost: Decimal
    maximum_gross_exposure: Decimal
    average_gross_exposure: Decimal
    average_exposure_rate: Decimal
    time_in_market_seconds: Decimal
    time_in_market_proportion: Decimal


@dataclass(frozen=True, slots=True)
class CanonicalReport:
    """One logical report shared without recalculation across all formats."""

    metadata: ReportMetadata
    metrics: ReportMetrics
    logical_checksum: bytes

    def __post_init__(self) -> None:
        if len(self.logical_checksum) != 32:
            raise ValueError("logical report checksum must contain 32 bytes")


__all__ = [
    "REPORT_SCHEMA_VERSION",
    "SIMULATION_NOTICE",
    "BacktestReportInput",
    "CanonicalReport",
    "CompletedTrade",
    "EquityObservation",
    "ExecutionCostAssumptions",
    "MarketInterval",
    "ReportFormat",
    "ReportMetadata",
    "ReportMetrics",
    "WarmupCoverage",
]
