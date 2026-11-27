"""Exact Decimal metrics over one canonical completed-backtest read model."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
from hashlib import sha256
from itertools import pairwise

from app.reporting.read_models import (
    BacktestReportInput,
    CanonicalReport,
    EquityObservation,
    MarketInterval,
    ReportMetrics,
)

DECIMAL_PRECISION = 38
SECONDS_PER_DAY = Decimal(86400)
DAYS_PER_YEAR = Decimal(365)
PERCENTILE_90 = Decimal("0.90")


def calculate_report(source: BacktestReportInput) -> CanonicalReport:
    """Calculate the complete logical report once, using no binary floats."""
    trades = tuple(
        trade
        for trade in source.completed_trades
        if source.metadata.reporting_start
        <= trade.closed_at
        < source.metadata.reporting_end
    )
    day_counts = _trades_per_day(source)
    zero_days = tuple(day for day, count in day_counts if count == 0)
    inter_trade = tuple(
        _seconds(current.closed_at - previous.closed_at)
        for previous, current in pairwise(trades)
    )
    results = tuple(trade.net_realised_profit_and_loss for trade in trades)
    wins = tuple(result for result in results if result > 0)
    losses = tuple(result for result in results if result < 0)
    gross_profit = sum(wins, Decimal(0))
    gross_loss = abs(sum(losses, Decimal(0)))
    profit_factor, profit_factor_status = _profit_factor(
        gross_profit,
        gross_loss,
        trade_count=len(trades),
    )
    annualised, annualised_status = _annualised_return(source)
    drawdown_amount, drawdown_rate = _maximum_drawdown(source)
    maximum_exposure, average_exposure, average_exposure_rate = _exposure(source)
    market_seconds = _time_in_market(source.market_intervals, source)
    reporting_seconds = _seconds(
        source.metadata.reporting_end - source.metadata.reporting_start
    )
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        trade_count = len(trades)
        reporting_day_count = len(day_counts)
        metrics = ReportMetrics(
            trade_count=trade_count,
            reporting_day_count=reporting_day_count,
            trades_per_utc_day=day_counts,
            zero_trade_day_count=len(zero_days),
            zero_trade_day_proportion=(
                Decimal(0)
                if reporting_day_count == 0
                else Decimal(len(zero_days)) / Decimal(reporting_day_count)
            ),
            longest_zero_trade_day_streak=_longest_zero_streak(day_counts),
            median_inter_trade_seconds=_median(inter_trade),
            percentile_90_inter_trade_seconds=_percentile(
                inter_trade,
                PERCENTILE_90,
            ),
            maximum_inter_trade_seconds=(max(inter_trade) if inter_trade else None),
            total_return=(source.ending_equity - source.opening_equity)
            / source.opening_equity,
            annualised_return=annualised,
            annualised_return_status=annualised_status,
            maximum_drawdown_amount=drawdown_amount,
            maximum_drawdown_rate=drawdown_rate,
            win_rate=(
                None if trade_count == 0 else Decimal(len(wins)) / Decimal(trade_count)
            ),
            average_win=_average(wins),
            average_loss=_average(losses),
            expectancy_per_completed_trade=(
                None
                if trade_count == 0
                else sum(results, Decimal(0)) / Decimal(trade_count)
            ),
            profit_factor=profit_factor,
            profit_factor_status=profit_factor_status,
            gross_realised_profit_and_loss=sum(
                (trade.gross_realised_profit_and_loss for trade in trades),
                Decimal(0),
            ),
            net_realised_profit_and_loss=sum(results, Decimal(0)),
            fees=source.incurred_fees,
            spread_cost=source.incurred_spread_cost,
            slippage_cost=source.incurred_slippage_cost,
            maximum_gross_exposure=maximum_exposure,
            average_gross_exposure=average_exposure,
            average_exposure_rate=average_exposure_rate,
            time_in_market_seconds=market_seconds,
            time_in_market_proportion=market_seconds / reporting_seconds,
        )
    logical_checksum = sha256(_logical_metric_payload(source, metrics)).digest()
    return CanonicalReport(
        metadata=source.metadata,
        metrics=metrics,
        logical_checksum=logical_checksum,
    )


def _trades_per_day(source: BacktestReportInput) -> tuple[tuple[date, int], ...]:
    start = source.metadata.reporting_start.astimezone(UTC)
    end = source.metadata.reporting_end.astimezone(UTC)
    last_included = end - timedelta(microseconds=1)
    current = start.date()
    final = last_included.date()
    counts: list[tuple[date, int]] = []
    while current <= final:
        count = sum(
            1
            for trade in source.completed_trades
            if trade.closed_at.astimezone(UTC).date() == current
            and start <= trade.closed_at < end
        )
        counts.append((current, count))
        current += timedelta(days=1)
    return tuple(counts)


def _longest_zero_streak(day_counts: tuple[tuple[date, int], ...]) -> int:
    longest = 0
    current = 0
    for _day, count in day_counts:
        if count == 0:
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return longest


def _median(values: tuple[Decimal, ...]) -> Decimal | None:
    if not values:
        return None
    ordered = sorted(values)
    midpoint = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[midpoint]
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        return (ordered[midpoint - 1] + ordered[midpoint]) / Decimal(2)


def _percentile(
    values: tuple[Decimal, ...],
    percentile: Decimal,
) -> Decimal | None:
    """Use deterministic inclusive linear interpolation at (n - 1) x p."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        rank = Decimal(len(ordered) - 1) * percentile
        lower = int(rank)
        upper = min(lower + 1, len(ordered) - 1)
        fraction = rank - Decimal(lower)
        return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def _average(values: tuple[Decimal, ...]) -> Decimal | None:
    if not values:
        return None
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        return sum(values, Decimal(0)) / Decimal(len(values))


def _profit_factor(
    gross_profit: Decimal,
    gross_loss: Decimal,
    *,
    trade_count: int,
) -> tuple[Decimal | None, str]:
    if trade_count == 0:
        return None, "NO_COMPLETED_TRADES"
    if gross_loss == 0:
        return (
            (None, "NO_GROSS_LOSS")
            if gross_profit > 0
            else (None, "NO_GAIN_OR_LOSS")
        )
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        return gross_profit / gross_loss, "DEFINED"


def _annualised_return(source: BacktestReportInput) -> tuple[Decimal | None, str]:
    duration_seconds = _seconds(
        source.metadata.reporting_end - source.metadata.reporting_start
    )
    if duration_seconds < SECONDS_PER_DAY:
        return None, "RANGE_SHORTER_THAN_ONE_DAY"
    if source.ending_equity <= 0:
        return None, "NON_POSITIVE_ENDING_EQUITY"
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        years = duration_seconds / (SECONDS_PER_DAY * DAYS_PER_YEAR)
        return (
            context.power(source.ending_equity / source.opening_equity, Decimal(1) / years)
            - Decimal(1),
            "DEFINED",
        )


def _maximum_drawdown(source: BacktestReportInput) -> tuple[Decimal, Decimal]:
    observations = _observations_in_range(source)
    peak = source.opening_equity
    maximum_amount = Decimal(0)
    maximum_rate = Decimal(0)
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        for observation in observations:
            peak = max(peak, observation.equity)
            amount = peak - observation.equity
            rate = Decimal(0) if peak == 0 else amount / peak
            if rate > maximum_rate or (
                rate == maximum_rate and amount > maximum_amount
            ):
                maximum_amount = amount
                maximum_rate = rate
        ending_amount = peak - source.ending_equity
        ending_rate = Decimal(0) if peak == 0 else ending_amount / peak
        if ending_rate > maximum_rate or (
            ending_rate == maximum_rate and ending_amount > maximum_amount
        ):
            maximum_amount = ending_amount
            maximum_rate = ending_rate
    return maximum_amount, maximum_rate


def _exposure(source: BacktestReportInput) -> tuple[Decimal, Decimal, Decimal]:
    start = source.metadata.reporting_start
    end = source.metadata.reporting_end
    observations = _observations_in_range(source)
    prior = tuple(
        observation
        for observation in source.equity_observations
        if observation.observed_at <= start
    )
    current = (
        prior[-1]
        if prior
        else EquityObservation(start, 0, source.opening_equity, Decimal(0))
    )
    cursor = start
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        exposure_area = Decimal(0)
        equity_area = Decimal(0)
        maximum = current.gross_exposure
        for observation in observations:
            duration = _seconds(observation.observed_at - cursor)
            exposure_area += current.gross_exposure * duration
            equity_area += current.equity * duration
            current = observation
            cursor = observation.observed_at
            maximum = max(maximum, observation.gross_exposure)
        final_duration = _seconds(end - cursor)
        exposure_area += current.gross_exposure * final_duration
        equity_area += current.equity * final_duration
        total_seconds = _seconds(end - start)
        average = exposure_area / total_seconds
        average_equity = equity_area / total_seconds
        rate = Decimal(0) if average_equity == 0 else average / average_equity
    return maximum, average, rate


def _observations_in_range(
    source: BacktestReportInput,
) -> tuple[EquityObservation, ...]:
    return tuple(
        observation
        for observation in source.equity_observations
        if source.metadata.reporting_start < observation.observed_at
        <= source.metadata.reporting_end
    )


def _time_in_market(
    intervals: tuple[MarketInterval, ...],
    source: BacktestReportInput,
) -> Decimal:
    start = source.metadata.reporting_start
    end = source.metadata.reporting_end
    clipped = sorted(
        (
            max(interval.opened_at, start),
            min(interval.closed_at or end, end),
        )
        for interval in intervals
        if interval.opened_at < end and (interval.closed_at or end) > start
    )
    if not clipped:
        return Decimal(0)
    merged: list[tuple[datetime, datetime]] = []
    for interval_start, interval_end in clipped:
        if not merged or interval_start > merged[-1][1]:
            merged.append((interval_start, interval_end))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], interval_end))
    return sum((_seconds(stop - begin) for begin, stop in merged), Decimal(0))


def _seconds(value: timedelta) -> Decimal:
    if value < timedelta(0):
        raise ValueError("duration must be non-negative")
    return (
        Decimal(value.days) * SECONDS_PER_DAY
        + Decimal(value.seconds)
        + Decimal(value.microseconds) / Decimal(1_000_000)
    )


def _logical_metric_payload(source: BacktestReportInput, metrics: ReportMetrics) -> bytes:
    values = (
        str(source.metadata.run_id),
        source.metadata.run_result_checksum.hex(),
        str(source.metadata.dataset_id),
        source.metadata.dataset_checksum.hex(),
        str(source.metadata.configuration_id),
        source.metadata.configuration_checksum.hex(),
        source.metadata.report_created_at.isoformat(),
        repr(metrics),
    )
    return "\x1f".join(values).encode("utf-8")


__all__ = ["calculate_report"]
