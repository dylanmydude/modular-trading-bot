"""Golden performance, inactivity, cost and exposure metric tests."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal, localcontext

from app.reporting.metrics import calculate_report
from app.reporting.read_models import BacktestReportInput
from tests.unit.reporting.conftest import START


def test_golden_completed_trade_metrics(report_source: BacktestReportInput) -> None:
    metrics = calculate_report(report_source).metrics

    assert metrics.trade_count == 4
    assert tuple(count for _day, count in metrics.trades_per_utc_day) == (1, 1, 0, 2, 0)
    assert metrics.reporting_day_count == 5
    assert metrics.zero_trade_day_count == 2
    assert metrics.zero_trade_day_proportion == Decimal("0.4")
    assert metrics.longest_zero_trade_day_streak == 1
    assert metrics.median_inter_trade_seconds == Decimal("86400")
    assert metrics.percentile_90_inter_trade_seconds == Decimal("155520")
    assert metrics.maximum_inter_trade_seconds == Decimal("172800")
    assert metrics.total_return == Decimal("0.023")
    assert metrics.annualised_return is not None
    assert metrics.annualised_return_status == "DEFINED"
    assert metrics.maximum_drawdown_amount == Decimal("20")
    assert metrics.maximum_drawdown_rate == _ratio("20", "1030")
    assert metrics.win_rate == Decimal("0.5")
    assert metrics.average_win == Decimal("15")
    assert metrics.average_loss == Decimal("-3.5")
    assert metrics.expectancy_per_completed_trade == Decimal("5.75")
    assert metrics.profit_factor == _ratio("30", "7")
    assert metrics.profit_factor_status == "DEFINED"
    assert metrics.gross_realised_profit_and_loss == Decimal("31")
    assert metrics.net_realised_profit_and_loss == Decimal("23")
    assert metrics.fees == Decimal("8")
    assert metrics.spread_cost == Decimal("4")
    assert metrics.slippage_cost == Decimal("2")


def test_exposure_and_time_in_market_are_time_weighted_and_union_based(
    report_source: BacktestReportInput,
) -> None:
    metrics = calculate_report(report_source).metrics

    assert metrics.maximum_gross_exposure == Decimal("300")
    assert metrics.average_gross_exposure == Decimal("75")
    assert metrics.average_exposure_rate == _ratio("75", "1023.7")
    assert metrics.time_in_market_seconds == Decimal("43200")
    assert metrics.time_in_market_proportion == Decimal("0.1")


def test_zero_trade_run_is_valid_and_divisions_are_explicit(
    zero_trade_source: BacktestReportInput,
) -> None:
    metrics = calculate_report(zero_trade_source).metrics

    assert metrics.trade_count == 0
    assert metrics.zero_trade_day_count == 5
    assert metrics.zero_trade_day_proportion == Decimal(1)
    assert metrics.longest_zero_trade_day_streak == 5
    assert metrics.median_inter_trade_seconds is None
    assert metrics.percentile_90_inter_trade_seconds is None
    assert metrics.maximum_inter_trade_seconds is None
    assert metrics.win_rate is None
    assert metrics.average_win is None
    assert metrics.average_loss is None
    assert metrics.expectancy_per_completed_trade is None
    assert metrics.profit_factor is None
    assert metrics.profit_factor_status == "NO_COMPLETED_TRADES"
    assert metrics.total_return == 0
    assert metrics.maximum_drawdown_rate == 0
    assert metrics.time_in_market_proportion == 0


def test_annualised_return_is_omitted_for_an_intraday_range(
    zero_trade_source: BacktestReportInput,
) -> None:
    source = replace(
        zero_trade_source,
        metadata=replace(
            zero_trade_source.metadata,
            reporting_end=START + timedelta(hours=12),
        ),
    )

    metrics = calculate_report(source).metrics

    assert metrics.annualised_return is None
    assert metrics.annualised_return_status == "RANGE_SHORTER_THAN_ONE_DAY"


def _ratio(numerator: str, denominator: str) -> Decimal:
    with localcontext() as context:
        context.prec = 38
        return Decimal(numerator) / Decimal(denominator)
