"""Fill-derived long-only position lifecycle and holding state."""

from dataclasses import replace
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from uuid import UUID

from app.domain.events.completed_candle import CompletedCandleEvent, require_completed_candle_event
from app.domain.models.configuration import StopParameters
from app.domain.models.intents import TradeSide
from app.domain.models.orders import Fill
from app.domain.models.portfolio import Position, PositionStatus
from app.domain.value_objects.identifiers import PortfolioId, PositionId
from app.domain.value_objects.money import ensure_positive_decimal
from app.portfolio.valuation import (
    DECIMAL_PRECISION,
    realised_profit_and_loss,
    unrealised_profit_and_loss,
)

POSITION_NAMESPACE = UUID("1181786a-74ba-5e16-be50-912732237a91")


class PositionStateError(ValueError):
    """Raised when a fill would violate the long-only position lifecycle."""


def open_long_position(
    *,
    portfolio_id: PortfolioId,
    fill: Fill,
    stop_distance: Decimal,
    stop_parameters: StopParameters,
) -> Position:
    """Create one position from a complete buy fill and freeze risk levels."""
    if fill.side is not TradeSide.BUY:
        raise PositionStateError("only a buy fill may open a long position")
    checked_distance = ensure_positive_decimal(stop_distance, "stop distance")
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        stop_price = fill.price - checked_distance
        target_price = (
            fill.price + stop_parameters.reward_to_risk_multiple * checked_distance
        ).quantize(Decimal("0.000000000000000001"), rounding=ROUND_HALF_UP)
        initial_risk = fill.quantity * checked_distance
    if stop_price < Decimal(0):
        raise PositionStateError("fixed stop price must not be negative")
    return Position(
        position_id=PositionId.from_stable_key(POSITION_NAMESPACE, str(fill.fill_id)),
        portfolio_id=portfolio_id,
        instrument=fill.instrument,
        entry_fill_id=fill.fill_id,
        quantity=fill.quantity,
        average_entry_price=fill.price,
        fixed_stop_price=stop_price,
        fixed_target_price=target_price,
        completed_holding_candles=0,
        last_counted_candle_open_timestamp=None,
        opened_at=fill.filled_at,
        closed_at=None,
        realised_profit_and_loss=Decimal(0),
        unrealised_profit_and_loss=-fill.fee,
        status=PositionStatus.OPEN,
        configuration_id=fill.configuration_id,
        opened_quantity=fill.quantity,
        initial_monetary_risk=initial_risk,
        last_valuation_at=fill.filled_at,
    )


def close_long_position(
    *, position: Position, fill: Fill, entry_fee: Decimal
) -> Position:
    """Close the full fill-derived long quantity; partial closes are forbidden."""
    if position.status is PositionStatus.CLOSED:
        if position.exit_fill_id == fill.fill_id:
            return position
        raise PositionStateError("a closed position cannot receive another fill")
    if fill.side is not TradeSide.SELL:
        raise PositionStateError("only a sell fill may close a long position")
    if fill.instrument != position.instrument or fill.quantity != position.quantity:
        raise PositionStateError("sell fill must close the exact active position")
    realised = realised_profit_and_loss(
        entry_price=position.average_entry_price,
        exit_price=fill.price,
        quantity=fill.quantity,
        entry_fee=entry_fee,
        exit_fee=fill.fee,
    )
    return replace(
        position,
        quantity=Decimal(0),
        exit_fill_id=fill.fill_id,
        closed_at=fill.filled_at,
        realised_profit_and_loss=realised,
        unrealised_profit_and_loss=Decimal(0),
        status=PositionStatus.CLOSED,
        last_valuation_at=fill.filled_at,
    )


def mark_position(
    *, position: Position, mark_price: Decimal, entry_fee: Decimal, valued_at: datetime
) -> Position:
    """Update only the rebuildable unrealised-P&L projection."""
    if position.status is PositionStatus.CLOSED:
        return position
    return replace(
        position,
        unrealised_profit_and_loss=unrealised_profit_and_loss(
            position=position,
            mark_price=mark_price,
            entry_fee=entry_fee,
        ),
        last_valuation_at=valued_at,
    )


def count_holding_candle(
    position: Position, event: CompletedCandleEvent
) -> Position:
    """Count one consecutive holding candle once, at its completed close."""
    candle = require_completed_candle_event(event)
    if position.status is PositionStatus.CLOSED:
        return position
    if candle.instrument != position.instrument:
        raise PositionStateError("holding candle instrument does not match position")
    if candle.open_timestamp < position.opened_at:
        raise PositionStateError("a pre-entry candle cannot count toward holding")
    previous = position.last_counted_candle_open_timestamp
    if previous == candle.open_timestamp:
        return position
    expected_open = position.opened_at if previous is None else previous + candle.interval.duration
    if candle.open_timestamp != expected_open:
        raise PositionStateError("holding candles must be consecutive from the entry open")
    if position.completed_holding_candles >= 16:
        raise PositionStateError("holding candle count cannot exceed 16")
    return replace(
        position,
        completed_holding_candles=position.completed_holding_candles + 1,
        last_counted_candle_open_timestamp=candle.open_timestamp,
    )
