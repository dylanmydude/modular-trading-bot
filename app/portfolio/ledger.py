"""Append-only exact balance-ledger domain rules."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from app.domain.models.intents import TradeSide
from app.domain.models.orders import Fill
from app.domain.value_objects.identifiers import (
    AuditEventId,
    FillId,
    LedgerEntryId,
    LedgerGroupId,
    OrderId,
    PortfolioId,
)
from app.domain.value_objects.money import ensure_decimal
from app.domain.value_objects.time import ensure_utc

LEDGER_GROUP_NAMESPACE = UUID("b7dbd25e-da44-5234-ab54-bcb125149bc5")
LEDGER_ENTRY_NAMESPACE = UUID("7bd2942b-0cd4-5a03-9baf-86131200a95a")


class LedgerBucket(StrEnum):
    """Cash and analytic ledger buckets."""

    AVAILABLE = "available"
    RESERVED = "reserved"
    REALISED_PNL = "realised_pnl"


class LedgerEntryType(StrEnum):
    """Version-one append-only movement vocabulary."""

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


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    """One immutable signed movement in an authoritative ledger group."""

    entry_id: LedgerEntryId
    group_id: LedgerGroupId
    portfolio_id: PortfolioId
    asset: str
    bucket: LedgerBucket
    entry_type: LedgerEntryType
    amount: Decimal
    idempotency_key: str
    effective_at: datetime
    created_at: datetime
    description: str
    order_id: OrderId | None = None
    fill_id: FillId | None = None
    audit_event_id: AuditEventId | None = None
    ledger_sequence: int | None = None

    def __post_init__(self) -> None:
        if not self.asset or not self.idempotency_key or not self.description:
            raise ValueError("ledger asset, idempotency key and description are required")
        ensure_decimal(self.amount, "ledger amount")
        if self.amount == Decimal(0):
            raise ValueError("ledger amount must not be zero")
        ensure_utc(self.effective_at, "ledger effective time")
        ensure_utc(self.created_at, "ledger creation time")
        if self.ledger_sequence is not None and self.ledger_sequence <= 0:
            raise ValueError("persisted ledger sequence must be positive")
        if self.entry_type is LedgerEntryType.DEPOSIT and self.audit_event_id is None:
            raise ValueError("opening deposit requires audit authority")
        fill_types = {
            LedgerEntryType.BUY_NOTIONAL,
            LedgerEntryType.BUY_ASSET,
            LedgerEntryType.SELL_ASSET,
            LedgerEntryType.SELL_PROCEEDS,
            LedgerEntryType.FEE,
            LedgerEntryType.REALISED_PNL,
        }
        if self.entry_type in fill_types and (self.fill_id is None or self.order_id is None):
            raise ValueError("fill accounting movements require order and fill identity")
        if self.entry_type is LedgerEntryType.REALISED_PNL and (
            self.bucket is not LedgerBucket.REALISED_PNL
        ):
            raise ValueError("realised P&L must use the analytic bucket")


@dataclass(frozen=True, slots=True)
class LedgerGroup:
    """One atomic deposit or complete-fill accounting group."""

    group_id: LedgerGroupId
    portfolio_id: PortfolioId
    entries: tuple[LedgerEntry, ...]

    def __post_init__(self) -> None:
        if not self.entries:
            raise ValueError("ledger group requires at least one movement")
        keys: set[str] = set()
        semantics: set[tuple[FillId | None, LedgerEntryType, str, LedgerBucket]] = set()
        for entry in self.entries:
            if entry.group_id != self.group_id or entry.portfolio_id != self.portfolio_id:
                raise ValueError("ledger group identity must match every entry")
            if entry.idempotency_key in keys:
                raise ValueError("ledger idempotency keys must be unique")
            keys.add(entry.idempotency_key)
            semantic = (entry.fill_id, entry.entry_type, entry.asset, entry.bucket)
            if semantic in semantics:
                raise ValueError("ledger movement semantics must be unique within a group")
            semantics.add(semantic)


def opening_deposit_group(
    *,
    portfolio_id: PortfolioId,
    quote_asset: str,
    amount: Decimal,
    audit_event_id: AuditEventId,
    idempotency_key: str,
    occurred_at: datetime,
) -> LedgerGroup:
    """Create the sole authorised opening cash movement for a portfolio."""
    checked = ensure_decimal(amount, "opening deposit")
    if checked <= Decimal(0):
        raise ValueError("opening deposit must be positive")
    if not idempotency_key.strip():
        raise ValueError("deposit idempotency key must be non-empty")
    group_id = LedgerGroupId.from_stable_key(
        LEDGER_GROUP_NAMESPACE,
        f"deposit:{portfolio_id}:{idempotency_key}",
    )
    movement_key = f"deposit:{portfolio_id}:{idempotency_key}:{quote_asset}:available"
    entry = _entry(
        group_id=group_id,
        portfolio_id=portfolio_id,
        asset=quote_asset,
        bucket=LedgerBucket.AVAILABLE,
        entry_type=LedgerEntryType.DEPOSIT,
        amount=checked,
        idempotency_key=movement_key,
        effective_at=occurred_at,
        description="Opening simulated portfolio deposit",
        audit_event_id=audit_event_id,
    )
    return LedgerGroup(group_id=group_id, portfolio_id=portfolio_id, entries=(entry,))


def fill_ledger_group(
    *,
    portfolio_id: PortfolioId,
    order_id: OrderId,
    fill: Fill,
    realised_profit_and_loss: Decimal | None = None,
) -> LedgerGroup:
    """Create exact buy or sell movements from the complete fill authority."""
    group_id = LedgerGroupId.from_stable_key(
        LEDGER_GROUP_NAMESPACE,
        f"fill:{fill.fill_id}",
    )
    movements: Sequence[tuple[str, LedgerEntryType, Decimal]]
    if fill.side is TradeSide.BUY:
        movements = (
            (fill.instrument.quote_asset, LedgerEntryType.BUY_NOTIONAL, -fill.notional),
            (fill.instrument.base_asset, LedgerEntryType.BUY_ASSET, fill.quantity),
            (fill.instrument.quote_asset, LedgerEntryType.FEE, -fill.fee),
        )
    else:
        if realised_profit_and_loss is None:
            raise ValueError("sell accounting requires exact realised profit and loss")
        ensure_decimal(realised_profit_and_loss, "realised profit and loss")
        movements = (
            (fill.instrument.base_asset, LedgerEntryType.SELL_ASSET, -fill.quantity),
            (fill.instrument.quote_asset, LedgerEntryType.SELL_PROCEEDS, fill.notional),
            (fill.instrument.quote_asset, LedgerEntryType.FEE, -fill.fee),
            (
                fill.instrument.quote_asset,
                LedgerEntryType.REALISED_PNL,
                realised_profit_and_loss,
            ),
        )
    entries = tuple(
        _fill_entry(
            group_id=group_id,
            portfolio_id=portfolio_id,
            order_id=order_id,
            fill=fill,
            asset=asset,
            entry_type=entry_type,
            amount=amount,
        )
        for asset, entry_type, amount in movements
        if amount != Decimal(0)
    )
    return LedgerGroup(group_id=group_id, portfolio_id=portfolio_id, entries=entries)


def _fill_entry(
    *,
    group_id: LedgerGroupId,
    portfolio_id: PortfolioId,
    order_id: OrderId,
    fill: Fill,
    asset: str,
    entry_type: LedgerEntryType,
    amount: Decimal,
) -> LedgerEntry:
    bucket = (
        LedgerBucket.REALISED_PNL
        if entry_type is LedgerEntryType.REALISED_PNL
        else LedgerBucket.AVAILABLE
    )
    key = f"{fill.fill_id}:{entry_type.value.upper()}:{asset}:{bucket.value.upper()}"
    return _entry(
        group_id=group_id,
        portfolio_id=portfolio_id,
        asset=asset,
        bucket=bucket,
        entry_type=entry_type,
        amount=amount,
        idempotency_key=key,
        effective_at=fill.filled_at,
        description=f"Simulated fill {entry_type.value.replace('_', ' ')}",
        order_id=order_id,
        fill_id=fill.fill_id,
    )


def _entry(
    *,
    group_id: LedgerGroupId,
    portfolio_id: PortfolioId,
    asset: str,
    bucket: LedgerBucket,
    entry_type: LedgerEntryType,
    amount: Decimal,
    idempotency_key: str,
    effective_at: datetime,
    description: str,
    order_id: OrderId | None = None,
    fill_id: FillId | None = None,
    audit_event_id: AuditEventId | None = None,
) -> LedgerEntry:
    entry_id = LedgerEntryId.from_stable_key(LEDGER_ENTRY_NAMESPACE, idempotency_key)
    return LedgerEntry(
        entry_id=entry_id,
        group_id=group_id,
        portfolio_id=portfolio_id,
        asset=asset,
        bucket=bucket,
        entry_type=entry_type,
        amount=amount,
        idempotency_key=idempotency_key,
        effective_at=effective_at,
        created_at=effective_at,
        description=description,
        order_id=order_id,
        fill_id=fill_id,
        audit_event_id=audit_event_id,
    )
