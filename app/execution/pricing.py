"""Exact deterministic spread, slippage, tick and fee calculations."""

from dataclasses import dataclass
from decimal import Decimal, localcontext

from app.domain.models.configuration import ExecutionAssumptions
from app.domain.models.intents import TradeSide
from app.domain.value_objects.money import ensure_positive_decimal, ensure_rate
from app.execution.rounding import (
    DECIMAL_PRECISION,
    round_buy_price_up,
    round_sell_price_down,
)


@dataclass(frozen=True, slots=True)
class ExecutionPrice:
    """Auditable components of one adverse simulated price."""

    reference_price: Decimal
    unrounded_fill_price: Decimal
    fill_price: Decimal
    unit_spread_adjustment: Decimal
    unit_slippage_adjustment: Decimal


def calculate_execution_price(
    *,
    reference_price: Decimal,
    side: TradeSide,
    assumptions: ExecutionAssumptions,
    price_tick: Decimal,
) -> ExecutionPrice:
    """Apply the fixed adverse model and side-specific tick rounding."""
    checked_reference = ensure_positive_decimal(reference_price, "reference price")
    ensure_positive_decimal(price_tick, "price tick")
    if not isinstance(side, TradeSide):
        raise TypeError("side must be a TradeSide")
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        half_spread_rate = assumptions.total_spread_rate / Decimal(2)
        adverse_rate = half_spread_rate + assumptions.adverse_slippage_rate
        spread = checked_reference * half_spread_rate
        slippage = checked_reference * assumptions.adverse_slippage_rate
        if side is TradeSide.BUY:
            unrounded = checked_reference * (Decimal(1) + adverse_rate)
            rounded = round_buy_price_up(unrounded, price_tick)
        else:
            unrounded = checked_reference * (Decimal(1) - adverse_rate)
            rounded = round_sell_price_down(unrounded, price_tick)
    ensure_positive_decimal(unrounded, "unrounded fill price")
    ensure_positive_decimal(rounded, "rounded fill price")
    return ExecutionPrice(
        reference_price=checked_reference,
        unrounded_fill_price=unrounded,
        fill_price=rounded,
        unit_spread_adjustment=spread,
        unit_slippage_adjustment=slippage,
    )


def calculate_quote_fee(
    *, quantity: Decimal, fill_price: Decimal, fee_rate: Decimal
) -> Decimal:
    """Calculate a separate non-negative quote-asset fee."""
    checked_quantity = ensure_positive_decimal(quantity, "fee quantity")
    checked_price = ensure_positive_decimal(fill_price, "fee fill price")
    checked_fee_rate = ensure_rate(fee_rate, "fee rate")
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        return checked_quantity * checked_price * checked_fee_rate
