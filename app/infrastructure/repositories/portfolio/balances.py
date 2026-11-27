"""Cached balance projection repository with ledger reconstruction."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.models.portfolio import Balance
from app.domain.value_objects.identifiers import PortfolioId
from app.infrastructure.database.mappings.accounting import PortfolioBalanceRow
from app.portfolio.balances import apply_ledger_entries, reconstruct_balances
from app.portfolio.ledger import LedgerEntry

BALANCE_NAMESPACE = UUID("a72faf00-26af-59c7-9b8a-44551d0a6fd3")


class BalanceProjectionError(RuntimeError):
    """Raised when a cache differs from its authoritative ledger cut."""


class SqlAlchemyBalanceRepository:
    """Update balances only through persisted ledger entries."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def list(self, portfolio_id: PortfolioId, *, for_update: bool = False) -> tuple[Balance, ...]:
        statement = (
            select(PortfolioBalanceRow)
            .where(PortfolioBalanceRow.portfolio_id == portfolio_id.value)
            .order_by(PortfolioBalanceRow.asset_code)
        )
        if for_update:
            statement = statement.with_for_update()
        return tuple(self._to_domain(row) for row in self._session.scalars(statement))

    def apply_entries(
        self,
        *,
        portfolio_id: PortfolioId,
        entries: tuple[LedgerEntry, ...],
        updated_at: datetime,
    ) -> tuple[Balance, ...]:
        current = self.list(portfolio_id, for_update=True)
        projected = apply_ledger_entries(
            portfolio_id=portfolio_id,
            balances=current,
            entries=entries,
        )
        current_by_asset = {balance.asset: balance for balance in current}
        for balance in projected:
            checksum = balance.projection_checksum
            if checksum is None:
                raise BalanceProjectionError("projected balance checksum is missing")
            if balance == current_by_asset.get(balance.asset):
                continue
            row = self._session.scalar(
                select(PortfolioBalanceRow)
                .where(
                    PortfolioBalanceRow.portfolio_id == portfolio_id.value,
                    PortfolioBalanceRow.asset_code == balance.asset,
                )
                .with_for_update()
            )
            if row is None:
                from app.domain.value_objects.identifiers import DomainIdentifier

                row_id = DomainIdentifier.from_stable_key(
                    BALANCE_NAMESPACE,
                    f"{portfolio_id}:{balance.asset}",
                ).value
                row = PortfolioBalanceRow(
                    id=row_id,
                    portfolio_id=portfolio_id.value,
                    asset_code=balance.asset,
                    available_amount=balance.available,
                    reserved_amount=balance.reserved,
                    last_ledger_sequence=balance.last_ledger_sequence,
                    projection_checksum=checksum,
                    updated_at=updated_at,
                )
                self._session.add(row)
            else:
                row.available_amount = balance.available
                row.reserved_amount = balance.reserved
                row.last_ledger_sequence = balance.last_ledger_sequence
                row.projection_checksum = checksum
                row.updated_at = updated_at
        self._session.flush()
        return self.list(portfolio_id)

    def reconstruct(
        self, portfolio_id: PortfolioId, entries: tuple[LedgerEntry, ...]
    ) -> tuple[Balance, ...]:
        return reconstruct_balances(portfolio_id=portfolio_id, entries=entries)

    def assert_matches_ledger(
        self, portfolio_id: PortfolioId, entries: tuple[LedgerEntry, ...]
    ) -> tuple[Balance, ...]:
        expected = self.reconstruct(portfolio_id, entries)
        actual = self.list(portfolio_id)
        if actual != expected:
            raise BalanceProjectionError("cached balances do not match the ledger")
        return actual

    @staticmethod
    def _to_domain(row: PortfolioBalanceRow) -> Balance:
        return Balance(
            asset=row.asset_code,
            available=row.available_amount,
            reserved=row.reserved_amount,
            last_ledger_sequence=row.last_ledger_sequence,
            projection_checksum=row.projection_checksum,
        )
