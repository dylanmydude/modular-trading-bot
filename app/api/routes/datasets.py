"""Historical dataset import submission and inspection routes."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status

from app.api.dependencies import CommandService, OperatorActor, QueryService, ReaderActor
from app.api.idempotency import mutation_checksum, require_idempotency_key
from app.api.schemas import DatasetImportRequest, MutationEnvelope
from app.application.models.jobs import HistoricalImportJobPayload
from app.infrastructure.services.management import ManagementRequestContext

router = APIRouter(prefix="/datasets", tags=["datasets"])


@router.post("/imports", response_model=MutationEnvelope, status_code=status.HTTP_202_ACCEPTED)
def submit_import(
    payload: DatasetImportRequest,
    request: Request,
    actor: OperatorActor,
    service: CommandService,
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
) -> MutationEnvelope:
    result = service.submit_dataset_import(
        payload=HistoricalImportJobPayload(
            dataset_key=payload.dataset_key,
            requested_start=payload.requested_start,
            requested_end=payload.requested_end,
        ),
        priority=payload.priority,
        request_checksum=mutation_checksum(payload),
        context=ManagementRequestContext(
            actor=actor,
            request_id=request.state.request_id,
            correlation_id=request.state.correlation_id,
            idempotency_key=idempotency_key,
        ),
    )
    return MutationEnvelope(resource=result.resource, replayed=result.replayed)


@router.get("/by-key/{dataset_key}")
def get_dataset_by_key(
    dataset_key: str,
    _actor: ReaderActor,
    service: QueryService,
) -> dict[str, object]:
    return service.dataset_by_key(dataset_key)


@router.get("/{dataset_id}")
def get_dataset(
    dataset_id: UUID,
    _actor: ReaderActor,
    service: QueryService,
) -> dict[str, object]:
    return service.dataset(dataset_id)
