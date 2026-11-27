"""Report artifact inspection routes."""

from uuid import UUID

from fastapi import APIRouter

from app.api.dependencies import QueryService, ReaderActor

router = APIRouter(prefix="/reports", tags=["reports"])


@router.get("/{report_id}")
def get_report(report_id: UUID, _actor: ReaderActor, service: QueryService) -> dict[str, object]:
    return service.report(report_id)
