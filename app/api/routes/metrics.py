"""Authenticated read-only operational metric endpoint."""

from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.dependencies import QueryService, ReaderActor, get_metrics
from app.observability.metrics import MetricsRegistry

router = APIRouter(prefix="/metrics", tags=["metrics"])


@router.get("")
def metrics(
    _actor: ReaderActor,
    registry: Annotated[MetricsRegistry, Depends(get_metrics)],
    service: QueryService,
) -> dict[str, object]:
    return {"counters": registry.snapshot(), "durable_counters": service.safety_metrics()}
