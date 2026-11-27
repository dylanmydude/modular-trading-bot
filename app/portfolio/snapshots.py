"""Deterministic immutable portfolio snapshots."""

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, localcontext
from hashlib import sha256
from uuid import UUID

from app.domain.models.market_data import InstrumentId
from app.domain.models.orders import Fill
from app.domain.models.portfolio import Balance, PortfolioSnapshot, Position, PositionStatus
from app.domain.value_objects.identifiers import (
    ConfigurationId,
    FillId,
    PortfolioId,
    PortfolioSnapshotId,
    RunId,
    SessionId,
)
from app.domain.value_objects.money import ensure_non_negative_decimal
from app.domain.value_objects.time import ensure_utc
from app.portfolio.positions import mark_position
from app.portfolio.valuation import DECIMAL_PRECISION, portfolio_equity, position_exposure

SNAPSHOT_NAMESPACE = UUID("3f229c7b-d993-5c72-9079-8510a0035a87")


def build_portfolio_snapshot(
    *,
    portfolio_id: PortfolioId,
    context_id: RunId | SessionId,
    configuration_id: ConfigurationId,
    quote_asset: str,
    balances: tuple[Balance, ...],
    positions: tuple[Position, ...],
    fills: tuple[Fill, ...],
    mark_prices: Mapping[InstrumentId, Decimal],
    entry_fees: Mapping[FillId, Decimal],
    as_of: datetime,
    last_ledger_sequence: int,
    peak_equity: Decimal | None = None,
) -> PortfolioSnapshot:
    """Value exact cash and long holdings at one named ledger cut."""
    ensure_utc(as_of, "snapshot boundary")
    quote_matches = tuple(balance for balance in balances if balance.asset == quote_asset)
    if len(quote_matches) != 1:
        raise ValueError("snapshot requires exactly one quote-asset balance")
    quote_balance = quote_matches[0]
    marked: list[Position] = []
    exposures: list[tuple[InstrumentId, Decimal]] = []
    for position in positions:
        if position.status is PositionStatus.CLOSED:
            marked.append(position)
            continue
        try:
            mark_price = mark_prices[position.instrument]
            entry_fee = entry_fees[position.entry_fill_id]
        except KeyError as error:
            raise ValueError("every open position requires a mark and entry fee") from error
        valued = mark_position(
            position=position,
            mark_price=mark_price,
            entry_fee=entry_fee,
            valued_at=as_of,
        )
        marked.append(valued)
        exposures.append(
            (
                position.instrument,
                position_exposure(position=valued, mark_price=mark_price),
            )
        )
    exposures.sort(key=lambda item: str(item[0]))
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        holdings_value = sum((value for _, value in exposures), Decimal(0))
        equity = portfolio_equity(
            quote_balance=quote_balance,
            holdings_value=holdings_value,
        )
        realised = sum(
            (
                position.realised_profit_and_loss
                for position in marked
                if position.status is PositionStatus.CLOSED
            ),
            Decimal(0),
        )
        unrealised = sum(
            (
                position.unrealised_profit_and_loss
                for position in marked
                if position.status is not PositionStatus.CLOSED
            ),
            Decimal(0),
        )
        fees_total = sum((fill.fee for fill in fills), Decimal(0))
        slippage_total = sum((fill.slippage_amount for fill in fills), Decimal(0))
        high_water = equity if peak_equity is None else ensure_non_negative_decimal(
            peak_equity,
            "peak equity",
        )
        drawdown_amount = max(Decimal(0), high_water - equity)
        drawdown_rate = (
            Decimal(0) if high_water == Decimal(0) else drawdown_amount / high_water
        )
    valuation_prices = tuple(sorted(mark_prices.items(), key=lambda item: str(item[0])))
    identity_key = f"{portfolio_id}:{as_of.isoformat()}:{last_ledger_sequence}"
    snapshot_id = PortfolioSnapshotId.from_stable_key(SNAPSHOT_NAMESPACE, identity_key)
    checksum = snapshot_checksum(
        portfolio_id=portfolio_id,
        context_id=context_id,
        configuration_id=configuration_id,
        as_of=as_of,
        balances=balances,
        positions=tuple(marked),
        valuation_prices=valuation_prices,
        last_ledger_sequence=last_ledger_sequence,
    )
    return PortfolioSnapshot(
        portfolio_id=portfolio_id,
        balances=balances,
        positions=tuple(marked),
        equity=equity,
        realised_profit_and_loss=realised,
        unrealised_profit_and_loss=unrealised,
        observed_at=as_of,
        snapshot_id=snapshot_id,
        context_id=context_id,
        configuration_id=configuration_id,
        cash_available=quote_balance.available,
        cash_reserved=quote_balance.reserved,
        holdings_value=holdings_value,
        fees_total=fees_total,
        slippage_total=slippage_total,
        gross_exposure=holdings_value,
        per_instrument_exposure=tuple(exposures),
        valuation_prices=valuation_prices,
        drawdown_amount=drawdown_amount,
        drawdown_rate=drawdown_rate,
        last_ledger_sequence=last_ledger_sequence,
        snapshot_checksum=checksum,
    )


def snapshot_checksum(
    *,
    portfolio_id: PortfolioId,
    context_id: RunId | SessionId,
    configuration_id: ConfigurationId,
    as_of: datetime,
    balances: tuple[Balance, ...],
    positions: tuple[Position, ...],
    valuation_prices: tuple[tuple[InstrumentId, Decimal], ...],
    last_ledger_sequence: int,
) -> bytes:
    """Hash exact sorted projection inputs without binary floating point."""
    balance_values = tuple(
        f"{balance.asset}:{_decimal_text(balance.available)}:{_decimal_text(balance.reserved)}"
        for balance in sorted(balances, key=lambda value: value.asset)
    )
    position_values = tuple(
        ":".join(
            (
                str(position.position_id),
                position.status.value,
                _decimal_text(position.quantity),
                _decimal_text(position.realised_profit_and_loss),
                _decimal_text(position.unrealised_profit_and_loss),
                str(position.completed_holding_candles),
            )
        )
        for position in sorted(positions, key=lambda value: str(value.position_id))
    )
    price_values = tuple(
        f"{instrument}:{_decimal_text(price)}" for instrument, price in valuation_prices
    )
    payload = "\x1e".join(
        (
            str(portfolio_id),
            str(context_id),
            str(configuration_id),
            as_of.isoformat(),
            str(last_ledger_sequence),
            *balance_values,
            *position_values,
            *price_values,
        )
    )
    return sha256(payload.encode("utf-8")).digest()


def _decimal_text(value: Decimal) -> str:
    if value == Decimal(0):
        return "0"
    return format(value.normalize(), "f")
