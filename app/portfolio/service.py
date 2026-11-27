"""Pure fill-authoritative portfolio accounting service."""

from dataclasses import dataclass
from decimal import Decimal

from app.domain.models.configuration import StopParameters
from app.domain.models.orders import Fill
from app.domain.models.portfolio import Balance, Position, PositionStatus
from app.domain.value_objects.identifiers import OrderId, PortfolioId
from app.portfolio.balances import apply_ledger_entries
from app.portfolio.ledger import LedgerEntryType, LedgerGroup, fill_ledger_group
from app.portfolio.positions import (
    PositionStateError,
    close_long_position,
    open_long_position,
)


@dataclass(frozen=True, slots=True)
class FillApplication:
    """Pure immediate result before atomic persistence."""

    fill: Fill
    ledger_group: LedgerGroup
    balances: tuple[Balance, ...]
    position: Position


class PortfolioService:
    """Derive every accounting effect exclusively from a complete fill."""

    def apply_buy_fill(
        self,
        *,
        portfolio_id: PortfolioId,
        order_id: OrderId,
        fill: Fill,
        balances: tuple[Balance, ...],
        positions: tuple[Position, ...],
        stop_distance: Decimal,
        stop_parameters: StopParameters,
    ) -> FillApplication:
        """Spend quote cash, receive base asset and open exactly one long."""
        active = tuple(
            position
            for position in positions
            if position.instrument == fill.instrument
            and position.status in {PositionStatus.OPEN, PositionStatus.EXIT_PENDING}
        )
        if active:
            raise PositionStateError("scaling in and duplicate active positions are forbidden")
        position = open_long_position(
            portfolio_id=portfolio_id,
            fill=fill,
            stop_distance=stop_distance,
            stop_parameters=stop_parameters,
        )
        group = fill_ledger_group(
            portfolio_id=portfolio_id,
            order_id=order_id,
            fill=fill,
        )
        projected = apply_ledger_entries(
            portfolio_id=portfolio_id,
            balances=balances,
            entries=group.entries,
        )
        application = FillApplication(fill, group, projected, position)
        assert_immediate_consistency(application)
        return application

    def apply_sell_fill(
        self,
        *,
        portfolio_id: PortfolioId,
        order_id: OrderId,
        fill: Fill,
        balances: tuple[Balance, ...],
        position: Position,
        entry_fee: Decimal,
    ) -> FillApplication:
        """Dispose of the full base quantity and close the long with net P&L."""
        closed = close_long_position(position=position, fill=fill, entry_fee=entry_fee)
        group = fill_ledger_group(
            portfolio_id=portfolio_id,
            order_id=order_id,
            fill=fill,
            realised_profit_and_loss=closed.realised_profit_and_loss,
        )
        projected = apply_ledger_entries(
            portfolio_id=portfolio_id,
            balances=balances,
            entries=group.entries,
        )
        application = FillApplication(fill, group, projected, closed)
        assert_immediate_consistency(application)
        return application


def assert_immediate_consistency(application: FillApplication) -> None:
    """Fail before persistence if fill, ledger and position facts disagree."""
    fill = application.fill
    position = application.position
    entries = {entry.entry_type: entry for entry in application.ledger_group.entries}
    if any(entry.fill_id != fill.fill_id for entry in entries.values()):
        raise ValueError("every fill ledger movement must reference the same fill")
    if fill.side.value == "buy":
        if (
            position.entry_fill_id != fill.fill_id
            or position.quantity != fill.quantity
            or entries[LedgerEntryType.BUY_NOTIONAL].amount != -fill.notional
            or entries[LedgerEntryType.BUY_ASSET].amount != fill.quantity
        ):
            raise ValueError("buy fill accounting is internally inconsistent")
    elif (
        position.exit_fill_id != fill.fill_id
        or position.status is not PositionStatus.CLOSED
        or entries[LedgerEntryType.SELL_ASSET].amount != -fill.quantity
        or entries[LedgerEntryType.SELL_PROCEEDS].amount != fill.notional
    ):
        raise ValueError("sell fill accounting is internally inconsistent")
    fee_entry = entries.get(LedgerEntryType.FEE)
    if fill.fee == Decimal(0):
        if fee_entry is not None:
            raise ValueError("zero fee must not create a zero ledger movement")
    elif fee_entry is None or fee_entry.amount != -fill.fee:
        raise ValueError("fill fee ledger movement is inconsistent")
