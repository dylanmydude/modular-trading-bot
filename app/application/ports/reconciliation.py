"""Portfolio reconciliation service port."""

from collections.abc import Sequence
from typing import Protocol

from app.domain.models.orders import Fill, SimulatedOrder
from app.domain.models.portfolio import BalanceMovement, PortfolioSnapshot
from app.domain.models.state import ReconciliationResult
from app.domain.value_objects.identifiers import PortfolioId


class ReconciliationService(Protocol):
    """Compare fill-derived expectations with persisted projections."""

    def reconcile(
        self,
        portfolio_id: PortfolioId,
        orders: Sequence[SimulatedOrder],
        fills: Sequence[Fill],
        movements: Sequence[BalanceMovement],
        observed: PortfolioSnapshot,
    ) -> ReconciliationResult:
        """Return an auditable match or discrepancy result."""
        ...
