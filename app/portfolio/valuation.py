"""Exact long-only position and portfolio valuation equations."""

from decimal import Decimal, localcontext

from app.domain.models.portfolio import Balance, Position, PositionStatus
from app.domain.value_objects.money import ensure_non_negative_decimal, ensure_positive_decimal

DECIMAL_PRECISION = 38


def realised_profit_and_loss(
    *,
    entry_price: Decimal,
    exit_price: Decimal,
    quantity: Decimal,
    entry_fee: Decimal,
    exit_fee: Decimal,
) -> Decimal:
    """Return net long round-trip P&L including both quote-asset fees."""
    ensure_positive_decimal(entry_price, "entry price")
    ensure_positive_decimal(exit_price, "exit price")
    ensure_positive_decimal(quantity, "realised quantity")
    ensure_non_negative_decimal(entry_fee, "entry fee")
    ensure_non_negative_decimal(exit_fee, "exit fee")
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        return (exit_price - entry_price) * quantity - entry_fee - exit_fee


def unrealised_profit_and_loss(
    *, position: Position, mark_price: Decimal, entry_fee: Decimal
) -> Decimal:
    """Return current net long P&L, including the already-paid entry fee."""
    ensure_positive_decimal(mark_price, "mark price")
    ensure_non_negative_decimal(entry_fee, "entry fee")
    if position.status is PositionStatus.CLOSED:
        return Decimal(0)
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        return (
            (mark_price - position.average_entry_price) * position.quantity - entry_fee
        )


def position_exposure(*, position: Position, mark_price: Decimal) -> Decimal:
    """Return non-leveraged current notional exposure for one open long."""
    ensure_positive_decimal(mark_price, "mark price")
    if position.status is PositionStatus.CLOSED:
        return Decimal(0)
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        return position.quantity * mark_price


def portfolio_equity(
    *, quote_balance: Balance, holdings_value: Decimal
) -> Decimal:
    """Return quote cash plus marked long holdings without double counting P&L."""
    checked_holdings = ensure_non_negative_decimal(holdings_value, "holdings value")
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        return quote_balance.available + quote_balance.reserved + checked_holdings
