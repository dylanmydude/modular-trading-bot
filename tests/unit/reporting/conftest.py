"""Canonical golden report inputs."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

import pytest

from app.domain.value_objects.identifiers import ConfigurationId, DatasetId, RunId
from app.reporting.read_models import (
    BacktestReportInput,
    CompletedTrade,
    EquityObservation,
    ExecutionCostAssumptions,
    MarketInterval,
    ReportMetadata,
    WarmupCoverage,
)

START = datetime(2024, 1, 1, tzinfo=UTC)
END = datetime(2024, 1, 6, tzinfo=UTC)


def trade(
    number: int,
    *,
    opened_at: datetime,
    closed_at: datetime,
    gross: str,
    net: str,
    fees: str,
    spread: str,
    slippage: str,
) -> CompletedTrade:
    return CompletedTrade(
        position_id=uuid5(NAMESPACE_URL, f"golden-report-trade:{number}"),
        instrument="BTC/USDT" if number % 2 else "ETH/USDT",
        opened_at=opened_at,
        closed_at=closed_at,
        gross_realised_profit_and_loss=Decimal(gross),
        net_realised_profit_and_loss=Decimal(net),
        fees=Decimal(fees),
        spread_cost=Decimal(spread),
        slippage_cost=Decimal(slippage),
    )


def golden_source() -> BacktestReportInput:
    trades = (
        trade(
            1,
            opened_at=START + timedelta(hours=10),
            closed_at=START + timedelta(hours=12),
            gross="12",
            net="10",
            fees="2",
            spread="1",
            slippage="0.5",
        ),
        trade(
            2,
            opened_at=START + timedelta(days=1, hours=10),
            closed_at=START + timedelta(days=1, hours=12),
            gross="-3",
            net="-5",
            fees="2",
            spread="1",
            slippage="0.5",
        ),
        trade(
            3,
            opened_at=START + timedelta(days=3, hours=10),
            closed_at=START + timedelta(days=3, hours=12),
            gross="23",
            net="20",
            fees="3",
            spread="1.5",
            slippage="0.75",
        ),
        trade(
            4,
            opened_at=START + timedelta(days=3, hours=11),
            closed_at=START + timedelta(days=3, hours=18),
            gross="-1",
            net="-2",
            fees="1",
            spread="0.5",
            slippage="0.25",
        ),
    )
    return BacktestReportInput(
        metadata=ReportMetadata(
            run_id=RunId.from_string("10000000-0000-4000-8000-000000000012"),
            run_key="golden-run",
            run_result_checksum=sha256(b"golden-run").digest(),
            dataset_id=DatasetId.from_string(
                "20000000-0000-4000-8000-000000000012"
            ),
            dataset_key="golden-dataset",
            dataset_checksum=sha256(b"golden-dataset").digest(),
            configuration_id=ConfigurationId.from_string(
                "30000000-0000-4000-8000-000000000012"
            ),
            configuration_checksum=sha256(b"golden-configuration").digest(),
            strategy_name="vwap_momentum",
            strategy_version="1.0.0",
            software_version="0.1.0",
            reporting_start=START,
            reporting_end=END,
            warmup=WarmupCoverage(
                coverage_start=START - timedelta(hours=6),
                completed_at=START,
                completed=True,
                warming_snapshot_count=42,
                ready_snapshot_count=100,
            ),
            execution_costs=ExecutionCostAssumptions(
                fee_rate=Decimal("0.0010"),
                total_spread_rate=Decimal("0.0002"),
                adverse_slippage_rate=Decimal("0.0001"),
                execution_delay_intervals=1,
            ),
            report_created_at=datetime(2024, 2, 1, tzinfo=UTC),
        ),
        opening_equity=Decimal("1000"),
        ending_equity=Decimal("1023"),
        completed_trades=trades,
        market_intervals=tuple(
            MarketInterval(trade.instrument, trade.opened_at, trade.closed_at)
            for trade in trades
        ),
        equity_observations=(
            EquityObservation(START, 0, Decimal("1000"), Decimal(0)),
            EquityObservation(
                START + timedelta(hours=6),
                1,
                Decimal("1030"),
                Decimal("100"),
            ),
            EquityObservation(
                START + timedelta(days=1),
                2,
                Decimal("1010"),
                Decimal(0),
            ),
            EquityObservation(
                START + timedelta(days=2),
                3,
                Decimal("1040"),
                Decimal("300"),
            ),
            EquityObservation(
                START + timedelta(days=3),
                4,
                Decimal("1023"),
                Decimal(0),
            ),
        ),
        incurred_fees=Decimal("8"),
        incurred_spread_cost=Decimal("4"),
        incurred_slippage_cost=Decimal("2"),
    )


@pytest.fixture
def report_source() -> BacktestReportInput:
    return golden_source()


@pytest.fixture
def zero_trade_source(report_source: BacktestReportInput) -> BacktestReportInput:
    return replace(
        report_source,
        ending_equity=report_source.opening_equity,
        completed_trades=(),
        market_intervals=(),
        equity_observations=(report_source.equity_observations[0],),
        incurred_fees=Decimal(0),
        incurred_spread_cost=Decimal(0),
        incurred_slippage_cost=Decimal(0),
    )


__all__ = ["END", "START", "golden_source", "trade"]
