"""Narrow unauthenticated process health endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse

from app.api.dependencies import get_readiness_service
from app.observability.health import ReadinessService

router = APIRouter()


@router.get("/live", status_code=status.HTTP_200_OK)
async def liveness() -> dict[str, str]:
    """Confirm that the API process can serve requests."""
    return {"status": "ok"}


@router.get("/ready", response_model=None)
def readiness(
    service: Annotated[ReadinessService, Depends(get_readiness_service)],
) -> dict[str, object] | JSONResponse:
    """Confirm safe configuration, PostgreSQL access and current migrations."""
    result = service.check()
    body: dict[str, object] = {
        "status": "ready" if result.ready else "not_ready",
        "checks": result.checks,
    }
    if result.ready:
        return body
    return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=body)
