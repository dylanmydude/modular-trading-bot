"""Explicit profit-factor zero-denominator behaviour."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from app.reporting.metrics import calculate_report
from app.reporting.read_models import BacktestReportInput, MarketInterval
from tests.unit.reporting.conftest import START, trade


@pytest.mark.parametrize(
    ("net_result", "expected_factor", "expected_status"),
    [
        ("10", None, "NO_GROSS_LOSS"),
        ("0", None, "NO_GAIN_OR_LOSS"),
        ("-10", Decimal(0), "DEFINED"),
    ],
)
def test_profit_factor_edge_cases(
    report_source: BacktestReportInput,
    net_result: str,
    expected_factor: Decimal | None,
    expected_status: str,
) -> None:
    only_trade = trade(
        9,
        opened_at=START + timedelta(hours=1),
        closed_at=START + timedelta(hours=2),
        gross=net_result,
        net=net_result,
        fees="0",
        spread="0",
        slippage="0",
    )
    source = replace(
        report_source,
        ending_equity=report_source.opening_equity + Decimal(net_result),
        completed_trades=(only_trade,),
        market_intervals=(
            MarketInterval(
                only_trade.instrument,
                only_trade.opened_at,
                only_trade.closed_at,
            ),
        ),
        incurred_fees=Decimal(0),
        incurred_spread_cost=Decimal(0),
        incurred_slippage_cost=Decimal(0),
    )

    metrics = calculate_report(source).metrics

    assert metrics.profit_factor == expected_factor
    assert metrics.profit_factor_status == expected_status
