"""Immutable historical configuration management routes."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status

from app.api.dependencies import CommandService, OperatorActor, QueryService, ReaderActor
from app.api.idempotency import mutation_checksum, require_idempotency_key
from app.api.schemas import ConfigurationCreateRequest, MutationEnvelope
from app.infrastructure.services.management import ManagementRequestContext

router = APIRouter(prefix="/configurations", tags=["configurations"])


@router.post("", response_model=MutationEnvelope, status_code=status.HTTP_201_CREATED)
def create_configuration(
    payload: ConfigurationCreateRequest,
    request: Request,
    actor: OperatorActor,
    service: CommandService,
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
) -> MutationEnvelope:
    result = service.create_configuration(
        configuration=payload.configuration,
        request_checksum=mutation_checksum(payload),
        context=ManagementRequestContext(
            actor=actor,
            request_id=request.state.request_id,
            correlation_id=request.state.correlation_id,
            idempotency_key=idempotency_key,
        ),
    )
    return MutationEnvelope(resource=result.resource, replayed=result.replayed)


@router.get("/{configuration_id}")
def get_configuration(
    configuration_id: UUID,
    _actor: ReaderActor,
    service: QueryService,
) -> dict[str, object]:
    return service.configuration(configuration_id)
