"""Fill-derived portfolio and position vocabulary."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from app.domain.models.market_data import InstrumentId
from app.domain.value_objects.identifiers import (
    ConfigurationId,
    FillId,
    PortfolioId,
    PortfolioSnapshotId,
    PositionId,
    RunId,
    SessionId,
)
from app.domain.value_objects.money import (
    ensure_decimal,
    ensure_non_negative_decimal,
    ensure_positive_decimal,
)
from app.domain.value_objects.time import ensure_utc


class BalanceMovementType(StrEnum):
    """Append-oriented paper-accounting movement types."""

    DEPOSIT = "deposit"
    RESERVE = "reserve"
    RELEASE = "release"
    BUY_NOTIONAL = "buy_notional"
    BUY_ASSET = "buy_asset"
    SELL_ASSET = "sell_asset"
    SELL_PROCEEDS = "sell_proceeds"
    FEE = "fee"
    REALISED_PNL = "realised_pnl"
    ADJUSTMENT = "adjustment"


class PositionStatus(StrEnum):
    """Single long-position lifecycle."""

    OPEN = "open"
    EXIT_PENDING = "exit_pending"
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class Balance:
    """Derived asset balance projection."""

    asset: str
    available: Decimal
    reserved: Decimal
    last_ledger_sequence: int = 0
    projection_checksum: bytes | None = None

    def __post_init__(self) -> None:
        if not self.asset:
            raise ValueError("balance asset must be non-empty")
        ensure_non_negative_decimal(self.available, "available balance")
        ensure_non_negative_decimal(self.reserved, "reserved balance")
        if (
            not isinstance(self.last_ledger_sequence, int)
            or isinstance(self.last_ledger_sequence, bool)
            or self.last_ledger_sequence < 0
        ):
            raise ValueError("last ledger sequence must be a non-negative integer")
        if self.projection_checksum is not None and len(self.projection_checksum) != 32:
            raise ValueError("balance projection checksum must contain 32 bytes")


@dataclass(frozen=True, slots=True)
class BalanceMovement:
    """One exact append-oriented accounting movement."""

    portfolio_id: PortfolioId
    asset: str
    movement_type: BalanceMovementType
    amount: Decimal
    occurred_at: datetime
    fill_id: FillId | None = None

    def __post_init__(self) -> None:
        if not self.asset:
            raise ValueError("movement asset must be non-empty")
        ensure_decimal(self.amount, "balance movement amount")
        ensure_utc(self.occurred_at, "movement timestamp")
        if self.amount == Decimal(0):
            raise ValueError("balance movement amount must not be zero")


@dataclass(frozen=True, slots=True)
class Position:
    """One fill-derived long spot position."""

    position_id: PositionId
    portfolio_id: PortfolioId
    instrument: InstrumentId
    entry_fill_id: FillId
    quantity: Decimal
    average_entry_price: Decimal
    fixed_stop_price: Decimal
    fixed_target_price: Decimal
    completed_holding_candles: int
    last_counted_candle_open_timestamp: datetime | None
    opened_at: datetime
    closed_at: datetime | None
    realised_profit_and_loss: Decimal
    unrealised_profit_and_loss: Decimal
    status: PositionStatus
    configuration_id: ConfigurationId | None = None
    exit_fill_id: FillId | None = None
    opened_quantity: Decimal | None = None
    initial_monetary_risk: Decimal | None = None
    last_valuation_at: datetime | None = None

    def __post_init__(self) -> None:
        ensure_non_negative_decimal(self.quantity, "position quantity")
        ensure_positive_decimal(self.average_entry_price, "average entry price")
        ensure_non_negative_decimal(self.fixed_stop_price, "fixed stop price")
        ensure_positive_decimal(self.fixed_target_price, "fixed target price")
        ensure_decimal(self.realised_profit_and_loss, "realised profit and loss")
        ensure_decimal(self.unrealised_profit_and_loss, "unrealised profit and loss")
        ensure_utc(self.opened_at, "position open timestamp")
        if self.last_counted_candle_open_timestamp is not None:
            ensure_utc(
                self.last_counted_candle_open_timestamp,
                "last counted candle open timestamp",
            )
        if self.closed_at is not None:
            ensure_utc(self.closed_at, "position close timestamp")
        if self.last_valuation_at is not None:
            ensure_utc(self.last_valuation_at, "last valuation timestamp")
        if not 0 <= self.completed_holding_candles <= 16:
            raise ValueError("holding-candle count must be between zero and 16")
        if self.fixed_stop_price >= self.average_entry_price:
            raise ValueError("fixed stop price must remain below entry")
        if self.fixed_target_price <= self.average_entry_price:
            raise ValueError("fixed target price must remain above entry")
        if self.opened_quantity is not None:
            ensure_positive_decimal(self.opened_quantity, "opened quantity")
        if self.initial_monetary_risk is not None:
            ensure_positive_decimal(self.initial_monetary_risk, "initial monetary risk")
        if self.status in {PositionStatus.OPEN, PositionStatus.EXIT_PENDING} and (
            self.quantity <= 0 or self.closed_at is not None
        ):
            raise ValueError("an open position requires positive quantity and no close timestamp")
        if self.status is PositionStatus.CLOSED and (
            self.quantity != 0 or self.closed_at is None or self.exit_fill_id is None
        ):
            raise ValueError("a closed position requires zero quantity and a close timestamp")
        if self.status is not PositionStatus.CLOSED and self.exit_fill_id is not None:
            raise ValueError("only a closed position may reference an exit fill")

    @property
    def original_quantity(self) -> Decimal:
        """Return immutable opening quantity while preserving older read models."""
        if self.opened_quantity is not None:
            return self.opened_quantity
        return self.quantity

    @property
    def monetary_risk(self) -> Decimal:
        """Return the frozen price-risk unit independent of fees."""
        if self.initial_monetary_risk is not None:
            return self.initial_monetary_risk
        return self.original_quantity * (self.average_entry_price - self.fixed_stop_price)


@dataclass(frozen=True, slots=True)
class PortfolioSnapshot:
    """Immutable portfolio projection at a validated mark boundary."""

    portfolio_id: PortfolioId
    balances: tuple[Balance, ...]
    positions: tuple[Position, ...]
    equity: Decimal
    realised_profit_and_loss: Decimal
    unrealised_profit_and_loss: Decimal
    observed_at: datetime
    snapshot_id: PortfolioSnapshotId | None = None
    context_id: RunId | SessionId | None = None
    configuration_id: ConfigurationId | None = None
    cash_available: Decimal = Decimal(0)
    cash_reserved: Decimal = Decimal(0)
    holdings_value: Decimal = Decimal(0)
    fees_total: Decimal = Decimal(0)
    slippage_total: Decimal = Decimal(0)
    gross_exposure: Decimal = Decimal(0)
    per_instrument_exposure: tuple[tuple[InstrumentId, Decimal], ...] = ()
    valuation_prices: tuple[tuple[InstrumentId, Decimal], ...] = ()
    drawdown_amount: Decimal = Decimal(0)
    drawdown_rate: Decimal = Decimal(0)
    last_ledger_sequence: int = 0
    snapshot_checksum: bytes | None = None

    def __post_init__(self) -> None:
        ensure_non_negative_decimal(self.equity, "portfolio equity")
        ensure_decimal(self.realised_profit_and_loss, "realised profit and loss")
        ensure_decimal(self.unrealised_profit_and_loss, "unrealised profit and loss")
        ensure_non_negative_decimal(self.cash_available, "cash available")
        ensure_non_negative_decimal(self.cash_reserved, "cash reserved")
        ensure_non_negative_decimal(self.holdings_value, "holdings value")
        ensure_non_negative_decimal(self.fees_total, "fees total")
        ensure_non_negative_decimal(self.slippage_total, "slippage total")
        ensure_non_negative_decimal(self.gross_exposure, "gross exposure")
        ensure_non_negative_decimal(self.drawdown_amount, "drawdown amount")
        ensure_non_negative_decimal(self.drawdown_rate, "drawdown rate")
        ensure_utc(self.observed_at, "portfolio snapshot timestamp")
        if self.snapshot_checksum is not None and len(self.snapshot_checksum) != 32:
            raise ValueError("portfolio snapshot checksum must contain 32 bytes")
        if (
            not isinstance(self.last_ledger_sequence, int)
            or isinstance(self.last_ledger_sequence, bool)
            or self.last_ledger_sequence < 0
        ):
            raise ValueError("snapshot ledger sequence must be non-negative")
        exposure_instruments: set[InstrumentId] = set()
        for instrument, exposure in self.per_instrument_exposure:
            if instrument in exposure_instruments:
                raise ValueError("snapshot exposure instruments must be unique")
            exposure_instruments.add(instrument)
            ensure_non_negative_decimal(exposure, "instrument exposure")
        valuation_instruments: set[InstrumentId] = set()
        for instrument, price in self.valuation_prices:
            if instrument in valuation_instruments:
                raise ValueError("snapshot valuation instruments must be unique")
            valuation_instruments.add(instrument)
            ensure_positive_decimal(price, "valuation price")
        if sum((value for _, value in self.per_instrument_exposure), Decimal(0)) != (
            self.gross_exposure
        ):
            raise ValueError("gross exposure must equal per-instrument exposure")
        instruments = tuple(
            position.instrument
            for position in self.positions
            if position.status in {PositionStatus.OPEN, PositionStatus.EXIT_PENDING}
        )
        if len(instruments) != len(set(instruments)):
            raise ValueError("a portfolio cannot contain two open positions for one instrument")
