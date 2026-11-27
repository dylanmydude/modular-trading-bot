"""Committed management API read repository."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from app.infrastructure.database.mappings.accounting import PortfolioBalanceRow, PositionRow
from app.infrastructure.database.mappings.contexts_jobs import (
    BacktestRunRow,
    JobRow,
    PaperSessionRow,
)
from app.infrastructure.database.mappings.decisions_execution import (
    FillRow,
    OrderRow,
    RiskDecisionRow,
    StrategyEvaluationRow,
    TradeIntentRow,
)
from app.infrastructure.database.mappings.market_data import HistoricalDatasetRow
from app.infrastructure.database.mappings.operations_audit_reporting import ReportArtifactRow
from app.infrastructure.database.mappings.reference_configuration import ConfigurationSnapshotRow

_HIDDEN_FIELDS = {
    "error_summary",
    "failure_summary",
    "lease_token",
    "source_address_hash",
}


def _safe_value(value: object) -> object:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, dict):
        return {str(key): _safe_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_value(item) for item in value]
    return value


def _record(row: Any) -> dict[str, object]:
    result: dict[str, object] = {}
    for attribute in row.__mapper__.column_attrs:
        name = str(attribute.key)
        if name not in _HIDDEN_FIELDS:
            result[name] = _safe_value(getattr(row, name))
    return result


class SqlAlchemyManagementReadRepository:
    """All SQLAlchemy inspection logic used by the HTTP read application service."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def configuration(self, configuration_id: UUID) -> dict[str, object] | None:
        return self._one(ConfigurationSnapshotRow, configuration_id)

    def dataset(self, dataset_id: UUID) -> dict[str, object] | None:
        return self._one(HistoricalDatasetRow, dataset_id)

    def dataset_by_key(self, dataset_key: str) -> dict[str, object] | None:
        row = self._session.scalar(
            select(HistoricalDatasetRow).where(HistoricalDatasetRow.dataset_key == dataset_key)
        )
        return None if row is None else _record(row)

    def job(self, job_id: UUID) -> dict[str, object] | None:
        return self._one(JobRow, job_id)

    def backtest(self, run_id: UUID) -> dict[str, object] | None:
        return self._one(BacktestRunRow, run_id)

    def paper_session(self, session_id: UUID) -> dict[str, object] | None:
        return self._one(PaperSessionRow, session_id)

    def report(self, report_id: UUID) -> dict[str, object] | None:
        return self._one(ReportArtifactRow, report_id)

    def reports(self, run_id: UUID, *, limit: int, offset: int) -> list[dict[str, object]]:
        return self._many(
            select(ReportArtifactRow)
            .where(ReportArtifactRow.backtest_run_id == run_id)
            .order_by(ReportArtifactRow.format, ReportArtifactRow.id),
            limit=limit,
            offset=offset,
        )

    def balances(
        self, portfolio_id: UUID, *, limit: int, offset: int
    ) -> list[dict[str, object]]:
        return self._many(
            select(PortfolioBalanceRow)
            .where(PortfolioBalanceRow.portfolio_id == portfolio_id)
            .order_by(PortfolioBalanceRow.asset_code, PortfolioBalanceRow.id),
            limit=limit,
            offset=offset,
        )

    def positions(
        self, portfolio_id: UUID, *, limit: int, offset: int
    ) -> list[dict[str, object]]:
        return self._many(
            select(PositionRow)
            .where(PositionRow.portfolio_id == portfolio_id)
            .order_by(PositionRow.opened_at, PositionRow.id),
            limit=limit,
            offset=offset,
        )

    def evaluations(
        self, run_id: UUID, *, limit: int, offset: int
    ) -> list[dict[str, object]]:
        return self._many(
            select(StrategyEvaluationRow)
            .where(StrategyEvaluationRow.backtest_run_id == run_id)
            .order_by(StrategyEvaluationRow.signal_candle_close_time, StrategyEvaluationRow.id),
            limit=limit,
            offset=offset,
        )

    def intents(
        self, run_id: UUID, *, limit: int, offset: int
    ) -> list[dict[str, object]]:
        return self._many(
            select(TradeIntentRow)
            .where(TradeIntentRow.backtest_run_id == run_id)
            .order_by(TradeIntentRow.signal_candle_close_time, TradeIntentRow.id),
            limit=limit,
            offset=offset,
        )

    def risk_decisions(
        self, run_id: UUID, *, limit: int, offset: int
    ) -> list[dict[str, object]]:
        return self._many(
            select(RiskDecisionRow)
            .join(TradeIntentRow, TradeIntentRow.id == RiskDecisionRow.trade_intent_id)
            .where(TradeIntentRow.backtest_run_id == run_id)
            .order_by(RiskDecisionRow.created_at, RiskDecisionRow.id),
            limit=limit,
            offset=offset,
        )

    def orders(self, run_id: UUID, *, limit: int, offset: int) -> list[dict[str, object]]:
        run = self._session.get(BacktestRunRow, run_id)
        if run is None:
            return []
        return self._many(
            select(OrderRow)
            .where(OrderRow.portfolio_id == run.portfolio_id)
            .order_by(OrderRow.due_open_time, OrderRow.id),
            limit=limit,
            offset=offset,
        )

    def fills(self, run_id: UUID, *, limit: int, offset: int) -> list[dict[str, object]]:
        run = self._session.get(BacktestRunRow, run_id)
        if run is None:
            return []
        return self._many(
            select(FillRow)
            .where(FillRow.portfolio_id == run.portfolio_id)
            .order_by(FillRow.fill_time, FillRow.id),
            limit=limit,
            offset=offset,
        )

    def _one(self, model: type[Any], identity: UUID) -> dict[str, object] | None:
        row = self._session.get(model, identity)
        return None if row is None else _record(row)

    def _many(
        self, statement: Select[tuple[Any]], *, limit: int, offset: int
    ) -> list[dict[str, object]]:
        rows = self._session.scalars(statement.limit(limit).offset(offset))
        return [_record(row) for row in rows]


__all__ = ["SqlAlchemyManagementReadRepository"]
