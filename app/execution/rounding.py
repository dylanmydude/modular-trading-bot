"""Exact increment rounding for simulated prices and quantities."""

from decimal import Decimal, localcontext

from app.domain.value_objects.money import (
    ensure_non_negative_decimal,
    ensure_positive_decimal,
)

DECIMAL_PRECISION = 38


def _increment_count(value: Decimal, increment: Decimal, *, round_up: bool) -> int:
    checked_value = ensure_non_negative_decimal(value, "rounding value")
    checked_increment = ensure_positive_decimal(increment, "rounding increment")
    value_numerator, value_denominator = checked_value.as_integer_ratio()
    increment_numerator, increment_denominator = checked_increment.as_integer_ratio()
    numerator = value_numerator * increment_denominator
    denominator = value_denominator * increment_numerator
    if round_up:
        return (numerator + denominator - 1) // denominator
    return numerator // denominator


def round_down_to_increment(value: Decimal, increment: Decimal) -> Decimal:
    """Round a non-negative Decimal down without a floating-point conversion."""
    count = _increment_count(value, increment, round_up=False)
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        return Decimal(count) * increment


def round_up_to_increment(value: Decimal, increment: Decimal) -> Decimal:
    """Round a non-negative Decimal up without a floating-point conversion."""
    count = _increment_count(value, increment, round_up=True)
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        return Decimal(count) * increment


def round_quantity_down(quantity: Decimal, quantity_step: Decimal) -> Decimal:
    """Apply the exchange quantity step without ever increasing quantity."""
    return round_down_to_increment(quantity, quantity_step)


def round_buy_price_up(price: Decimal, price_tick: Decimal) -> Decimal:
    """Round a buy fill adversely upward to the public price tick."""
    return round_up_to_increment(price, price_tick)


def round_sell_price_down(price: Decimal, price_tick: Decimal) -> Decimal:
    """Round a sell fill adversely downward to the public price tick."""
    return round_down_to_increment(price, price_tick)
