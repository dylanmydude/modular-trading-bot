"""Rebuildable balance projections over the append-only ledger."""

from decimal import Decimal
from hashlib import sha256

from app.domain.models.portfolio import Balance
from app.domain.value_objects.identifiers import PortfolioId
from app.portfolio.ledger import LedgerBucket, LedgerEntry


class InsufficientBalanceError(ValueError):
    """Raised when a cash ledger group would make a projection negative."""


def apply_ledger_entries(
    *,
    portfolio_id: PortfolioId,
    balances: tuple[Balance, ...],
    entries: tuple[LedgerEntry, ...],
) -> tuple[Balance, ...]:
    """Apply cash buckets exactly once and return a new sorted projection."""
    values = {balance.asset: balance for balance in balances}
    ordered_entries = (
        tuple(sorted(entries, key=lambda item: item.ledger_sequence or 0))
        if all(entry.ledger_sequence is not None for entry in entries)
        else entries
    )
    for entry in ordered_entries:
        if entry.portfolio_id != portfolio_id:
            raise ValueError("ledger entry belongs to a different portfolio")
        if entry.bucket is LedgerBucket.REALISED_PNL:
            continue
        current = values.get(
            entry.asset,
            Balance(entry.asset, available=Decimal(0), reserved=Decimal(0)),
        )
        if (
            entry.ledger_sequence is not None
            and entry.ledger_sequence <= current.last_ledger_sequence
        ):
            continue
        available = current.available
        reserved = current.reserved
        if entry.bucket is LedgerBucket.AVAILABLE:
            available += entry.amount
        else:
            reserved += entry.amount
        if available < 0 or reserved < 0:
            raise InsufficientBalanceError(f"insufficient {entry.asset} balance")
        sequence = max(current.last_ledger_sequence, entry.ledger_sequence or 0)
        values[entry.asset] = _balance(
            portfolio_id=portfolio_id,
            asset=entry.asset,
            available=available,
            reserved=reserved,
            sequence=sequence,
        )
    return tuple(values[asset] for asset in sorted(values))


def reconstruct_balances(
    *, portfolio_id: PortfolioId, entries: tuple[LedgerEntry, ...]
) -> tuple[Balance, ...]:
    """Rebuild every cached cash balance from authoritative ledger rows."""
    return apply_ledger_entries(portfolio_id=portfolio_id, balances=(), entries=entries)


def balance_projection_checksum(
    *,
    portfolio_id: PortfolioId,
    asset: str,
    available: Decimal,
    reserved: Decimal,
    sequence: int,
) -> bytes:
    """Hash the exact ledger cut represented by one cached balance."""
    payload = "\x1f".join(
        (
            str(portfolio_id),
            asset,
            _decimal_text(available),
            _decimal_text(reserved),
            str(sequence),
        )
    )
    return sha256(payload.encode("utf-8")).digest()


def _balance(
    *,
    portfolio_id: PortfolioId,
    asset: str,
    available: Decimal,
    reserved: Decimal,
    sequence: int,
) -> Balance:
    return Balance(
        asset=asset,
        available=available,
        reserved=reserved,
        last_ledger_sequence=sequence,
        projection_checksum=balance_projection_checksum(
            portfolio_id=portfolio_id,
            asset=asset,
            available=available,
            reserved=reserved,
            sequence=sequence,
        ),
    )


def _decimal_text(value: Decimal) -> str:
    if value == Decimal(0):
        return "0"
    return format(value.normalize(), "f")
