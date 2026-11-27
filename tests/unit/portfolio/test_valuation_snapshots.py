"""Exact unrealised P&L, exposure, equity and snapshot tests."""

from decimal import Decimal

from app.domain.models.portfolio import Balance
from app.portfolio.positions import open_long_position
from app.portfolio.snapshots import build_portfolio_snapshot
from app.portfolio.valuation import (
    portfolio_equity,
    position_exposure,
    unrealised_profit_and_loss,
)
from tests.unit.portfolio.conftest import (
    CONFIGURATION_ID,
    DEFAULT_TEST_STOP_PARAMETERS,
    ENTRY_AT,
    PORTFOLIO_ID,
    RUN_ID,
    build_fill,
)


def test_exact_unrealised_pnl_includes_paid_entry_fee() -> None:
    fill = build_fill()
    position = open_long_position(
        portfolio_id=PORTFOLIO_ID,
        fill=fill,
        stop_distance=Decimal("3"),
        stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
    )

    assert unrealised_profit_and_loss(
        position=position,
        mark_price=Decimal("105"),
        entry_fee=fill.fee,
    ) == Decimal("4.90")


def test_exact_equity_and_per_instrument_exposure() -> None:
    fill = build_fill()
    position = open_long_position(
        portfolio_id=PORTFOLIO_ID,
        fill=fill,
        stop_distance=Decimal("3"),
        stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
    )
    cash = Balance("USDT", Decimal("899.90"), Decimal(0))
    exposure = position_exposure(position=position, mark_price=Decimal("105"))

    assert exposure == Decimal("105")
    assert portfolio_equity(quote_balance=cash, holdings_value=exposure) == Decimal("1004.90")


def test_portfolio_snapshot_records_cash_pnl_equity_and_exposure() -> None:
    fill = build_fill()
    position = open_long_position(
        portfolio_id=PORTFOLIO_ID,
        fill=fill,
        stop_distance=Decimal("3"),
        stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
    )
    balances = (
        Balance("BTC", Decimal("1"), Decimal(0)),
        Balance("USDT", Decimal("899.90"), Decimal(0)),
    )
    snapshot = build_portfolio_snapshot(
        portfolio_id=PORTFOLIO_ID,
        context_id=RUN_ID,
        configuration_id=CONFIGURATION_ID,
        quote_asset="USDT",
        balances=balances,
        positions=(position,),
        fills=(fill,),
        mark_prices={fill.instrument: Decimal("105")},
        entry_fees={fill.fill_id: fill.fee},
        as_of=ENTRY_AT,
        last_ledger_sequence=4,
    )

    assert snapshot.cash_available == Decimal("899.90")
    assert snapshot.holdings_value == Decimal("105")
    assert snapshot.equity == Decimal("1004.90")
    assert snapshot.realised_profit_and_loss == Decimal(0)
    assert snapshot.unrealised_profit_and_loss == Decimal("4.90")
    assert snapshot.fees_total == Decimal("0.10")
    assert snapshot.gross_exposure == Decimal("105")
    assert snapshot.per_instrument_exposure == ((fill.instrument, Decimal("105")),)
    assert snapshot.snapshot_checksum is not None
