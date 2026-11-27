"""Durable job inspection and cooperative cancellation routes."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status

from app.api.dependencies import CommandService, OperatorActor, QueryService, ReaderActor
from app.api.idempotency import mutation_checksum, require_idempotency_key
from app.api.schemas import ApiRequest, MutationEnvelope
from app.infrastructure.services.management import ManagementRequestContext

router = APIRouter(prefix="/jobs", tags=["jobs"])


class _CancelRequest(ApiRequest):
    """Explicit empty body rejects every arbitrary cancellation input."""


@router.get("/{job_id}")
def get_job(job_id: UUID, _actor: ReaderActor, service: QueryService) -> dict[str, object]:
    return service.job(job_id)


@router.post(
    "/{job_id}/cancellation",
    response_model=MutationEnvelope,
    status_code=status.HTTP_202_ACCEPTED,
)
def cancel_job(
    job_id: UUID,
    payload: _CancelRequest,
    request: Request,
    actor: OperatorActor,
    service: CommandService,
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
) -> MutationEnvelope:
    result = service.cancel_job(
        job_id=job_id,
        request_checksum=mutation_checksum(payload),
        context=ManagementRequestContext(
            actor=actor,
            request_id=request.state.request_id,
            correlation_id=request.state.correlation_id,
            idempotency_key=idempotency_key,
        ),
    )
    return MutationEnvelope(resource=result.resource, replayed=result.replayed)
