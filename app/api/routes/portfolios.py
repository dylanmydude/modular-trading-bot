"""Committed balance and long-position inspection routes."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from app.api.dependencies import QueryService, ReaderActor

router = APIRouter(prefix="/portfolios", tags=["portfolios"])
PageLimit = Annotated[int, Query(ge=1, le=200)]
PageOffset = Annotated[int, Query(ge=0)]


@router.get("/{portfolio_id}/balances")
def list_balances(
    portfolio_id: UUID,
    _actor: ReaderActor,
    service: QueryService,
    limit: PageLimit = 100,
    offset: PageOffset = 0,
) -> dict[str, object]:
    return service.balances(portfolio_id, limit=limit, offset=offset)


@router.get("/{portfolio_id}/positions")
def list_positions(
    portfolio_id: UUID,
    _actor: ReaderActor,
    service: QueryService,
    limit: PageLimit = 100,
    offset: PageOffset = 0,
) -> dict[str, object]:
    return service.positions(portfolio_id, limit=limit, offset=offset)
