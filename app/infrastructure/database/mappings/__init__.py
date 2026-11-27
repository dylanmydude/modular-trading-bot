"""Import every mapping so SQLAlchemy exposes one complete schema metadata."""

from app.infrastructure.database.mappings.accounting import (
    BalanceLedgerEntryRow,
    PortfolioBalanceRow,
    PortfolioSnapshotRow,
    PositionRow,
)
from app.infrastructure.database.mappings.contexts_jobs import (
    BacktestRunRow,
    JobAttemptRow,
    JobRow,
    PaperPortfolioRow,
    PaperSessionRow,
    ProcessingCheckpointRow,
)
from app.infrastructure.database.mappings.decisions_execution import (
    ExecutableOpenObservationRow,
    FillRow,
    IndicatorSnapshotRow,
    OrderRow,
    ProcessingEventGuardRow,
    RiskDecisionRow,
    StrategyEvaluationRow,
    TradeIntentRow,
)
from app.infrastructure.database.mappings.market_data import (
    CandleRow,
    CandleSourceObservationRow,
    HistoricalDatasetCandleRow,
    HistoricalDatasetRow,
    MarketDataImportCheckpointRow,
    PaperCandleIngestionRow,
)
from app.infrastructure.database.mappings.operations_audit_reporting import (
    ApplicationEventRow,
    AuditEventRow,
    KillSwitchEventRow,
    ReconciliationDiscrepancyRow,
    ReconciliationRunRow,
    ReportArtifactRow,
)
from app.infrastructure.database.mappings.reference_configuration import (
    ConfigurationSnapshotRow,
    InstrumentRow,
    InstrumentRuleVersionRow,
    StrategyDefinitionRow,
)

__all__ = [
    "ApplicationEventRow",
    "AuditEventRow",
    "BacktestRunRow",
    "BalanceLedgerEntryRow",
    "CandleRow",
    "CandleSourceObservationRow",
    "ConfigurationSnapshotRow",
    "ExecutableOpenObservationRow",
    "FillRow",
    "HistoricalDatasetCandleRow",
    "HistoricalDatasetRow",
    "IndicatorSnapshotRow",
    "InstrumentRow",
    "InstrumentRuleVersionRow",
    "JobAttemptRow",
    "JobRow",
    "KillSwitchEventRow",
    "MarketDataImportCheckpointRow",
    "OrderRow",
    "PaperCandleIngestionRow",
    "PaperPortfolioRow",
    "PaperSessionRow",
    "PortfolioBalanceRow",
    "PortfolioSnapshotRow",
    "PositionRow",
    "ProcessingCheckpointRow",
    "ProcessingEventGuardRow",
    "ReconciliationDiscrepancyRow",
    "ReconciliationRunRow",
    "ReportArtifactRow",
    "RiskDecisionRow",
    "StrategyDefinitionRow",
    "StrategyEvaluationRow",
    "TradeIntentRow",
    "load_mappings",
]


def load_mappings() -> None:
    """Make explicit that importing this module registers every mapped table."""
