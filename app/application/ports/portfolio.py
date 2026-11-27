"""Fill-derived portfolio service port."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from app.domain.models.orders import Fill
from app.domain.models.portfolio import (
    Balance,
    BalanceMovement,
    PortfolioSnapshot,
    Position,
)
from app.domain.value_objects.identifiers import PortfolioId


@dataclass(frozen=True, slots=True)
class PortfolioUpdate:
    """Atomic projections and movements resulting from one fill."""

    balances: tuple[Balance, ...]
    position: Position
    movements: tuple[BalanceMovement, ...]
    snapshot: PortfolioSnapshot


class PortfolioService(Protocol):
    """Apply fills exactly once and derive portfolio projections."""

    def apply_fill(
        self,
        portfolio_id: PortfolioId,
        current: PortfolioSnapshot,
        fill: Fill,
        mark_price: Decimal,
    ) -> PortfolioUpdate:
        """Apply one complete fill and return its exact accounting effects."""
        ...
