"""Opening deposit and exact fill-ledger accounting tests."""

from dataclasses import replace
from decimal import Decimal

import pytest

from app.domain.models.intents import TradeSide
from app.domain.models.portfolio import Balance
from app.portfolio.balances import (
    InsufficientBalanceError,
    apply_ledger_entries,
    reconstruct_balances,
)
from app.portfolio.ledger import (
    LedgerEntryType,
    LedgerGroup,
    fill_ledger_group,
    opening_deposit_group,
)
from app.portfolio.service import PortfolioService
from tests.unit.portfolio.conftest import (
    AUDIT_ID,
    DEFAULT_TEST_STOP_PARAMETERS,
    ENTRY_AT,
    PORTFOLIO_ID,
    build_fill,
)


def opening_balances() -> tuple[Balance, ...]:
    group = opening_deposit_group(
        portfolio_id=PORTFOLIO_ID,
        quote_asset="USDT",
        amount=Decimal("1000"),
        audit_event_id=AUDIT_ID,
        idempotency_key="opening-1000",
        occurred_at=ENTRY_AT,
    )
    return apply_ledger_entries(
        portfolio_id=PORTFOLIO_ID,
        balances=(),
        entries=group.entries,
    )


def test_opening_paper_deposit_creates_authorised_quote_balance() -> None:
    group = opening_deposit_group(
        portfolio_id=PORTFOLIO_ID,
        quote_asset="USDT",
        amount=Decimal("1000.00"),
        audit_event_id=AUDIT_ID,
        idempotency_key="opening-1000",
        occurred_at=ENTRY_AT,
    )
    balances = reconstruct_balances(portfolio_id=PORTFOLIO_ID, entries=group.entries)

    assert len(group.entries) == 1
    assert group.entries[0].entry_type is LedgerEntryType.DEPOSIT
    assert len(balances) == 1
    assert balances[0].asset == "USDT"
    assert balances[0].available == Decimal("1000.00")
    assert balances[0].reserved == Decimal(0)
    assert balances[0].projection_checksum is not None


def test_buy_fill_debits_notional_and_fee_and_credits_base_asset() -> None:
    application = PortfolioService().apply_buy_fill(
        portfolio_id=PORTFOLIO_ID,
        order_id=build_fill().order_id,
        fill=build_fill(),
        balances=opening_balances(),
        positions=(),
        stop_distance=Decimal("3"),
        stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
    )
    movements = {entry.entry_type: entry.amount for entry in application.ledger_group.entries}
    balances = {balance.asset: balance for balance in application.balances}

    assert movements == {
        LedgerEntryType.BUY_NOTIONAL: Decimal("-100"),
        LedgerEntryType.BUY_ASSET: Decimal("1"),
        LedgerEntryType.FEE: Decimal("-0.10"),
    }
    assert balances["USDT"].available == Decimal("899.90")
    assert balances["BTC"].available == Decimal("1")


def test_sell_fill_returns_proceeds_fee_and_exact_realised_pnl() -> None:
    service = PortfolioService()
    buy = build_fill()
    opened = service.apply_buy_fill(
        portfolio_id=PORTFOLIO_ID,
        order_id=buy.order_id,
        fill=buy,
        balances=opening_balances(),
        positions=(),
        stop_distance=Decimal("3"),
        stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
    )
    sell = build_fill(side=TradeSide.SELL, price=Decimal("110"), fee=Decimal("0.11"))
    closed = service.apply_sell_fill(
        portfolio_id=PORTFOLIO_ID,
        order_id=sell.order_id,
        fill=sell,
        balances=opened.balances,
        position=opened.position,
        entry_fee=buy.fee,
    )
    movements = {entry.entry_type: entry.amount for entry in closed.ledger_group.entries}
    balances = {balance.asset: balance for balance in closed.balances}

    assert movements[LedgerEntryType.SELL_ASSET] == Decimal("-1")
    assert movements[LedgerEntryType.SELL_PROCEEDS] == Decimal("110")
    assert movements[LedgerEntryType.FEE] == Decimal("-0.11")
    assert movements[LedgerEntryType.REALISED_PNL] == Decimal("9.79")
    assert closed.position.realised_profit_and_loss == Decimal("9.79")
    assert balances["BTC"].available == Decimal(0)
    assert balances["USDT"].available == Decimal("1009.79")


def test_fee_is_separate_and_does_not_change_initial_price_risk() -> None:
    fill = build_fill(fee=Decimal("7.25"))
    application = PortfolioService().apply_buy_fill(
        portfolio_id=PORTFOLIO_ID,
        order_id=fill.order_id,
        fill=fill,
        balances=opening_balances(),
        positions=(),
        stop_distance=Decimal("3"),
        stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
    )

    assert application.position.monetary_risk == Decimal("3")
    assert application.position.unrealised_profit_and_loss == Decimal("-7.25")


def test_buy_rejects_balance_that_covers_notional_but_not_fee() -> None:
    with pytest.raises(InsufficientBalanceError, match="USDT"):
        PortfolioService().apply_buy_fill(
            portfolio_id=PORTFOLIO_ID,
            order_id=build_fill().order_id,
            fill=build_fill(),
            balances=(Balance("USDT", Decimal("100.05"), Decimal(0)),),
            positions=(),
            stop_distance=Decimal("3"),
            stop_parameters=DEFAULT_TEST_STOP_PARAMETERS,
        )


def test_balances_reconstruct_exactly_from_ledger_groups() -> None:
    deposit = opening_deposit_group(
        portfolio_id=PORTFOLIO_ID,
        quote_asset="USDT",
        amount=Decimal("1000"),
        audit_event_id=AUDIT_ID,
        idempotency_key="opening-1000",
        occurred_at=ENTRY_AT,
    )
    buy = build_fill()
    buy_group = fill_ledger_group(
        portfolio_id=PORTFOLIO_ID,
        order_id=buy.order_id,
        fill=buy,
    )
    reconstructed = reconstruct_balances(
        portfolio_id=PORTFOLIO_ID,
        entries=deposit.entries + buy_group.entries,
    )

    assert {balance.asset: balance.available for balance in reconstructed} == {
        "BTC": Decimal("1"),
        "USDT": Decimal("899.90"),
    }


def test_duplicate_ledger_semantic_is_rejected() -> None:
    group = fill_ledger_group(
        portfolio_id=PORTFOLIO_ID,
        order_id=build_fill().order_id,
        fill=build_fill(),
    )
    duplicate = replace(group.entries[0], entry_id=group.entries[1].entry_id)

    with pytest.raises(ValueError, match="idempotency keys"):
        LedgerGroup(
            group_id=group.group_id,
            portfolio_id=group.portfolio_id,
            entries=(*group.entries, duplicate),
        )


def test_decimal_values_are_exact_without_binary_float() -> None:
    fill = build_fill(price=Decimal("0.2"), quantity=Decimal("0.1"), fee=Decimal("0.00002"))
    group = fill_ledger_group(
        portfolio_id=PORTFOLIO_ID,
        order_id=fill.order_id,
        fill=fill,
    )

    assert fill.notional == Decimal("0.02")
    assert sum((entry.amount for entry in group.entries), Decimal(0)) == Decimal("0.07998")
    with pytest.raises(TypeError, match="Decimal"):
        build_fill(price=0.2)  # type: ignore[arg-type]
