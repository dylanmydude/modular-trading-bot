"""Authenticated explicit paper-session lifecycle routes."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status

from app.api.dependencies import CommandService, OperatorActor, QueryService, ReaderActor
from app.api.idempotency import mutation_checksum, require_idempotency_key
from app.api.schemas import (
    MutationEnvelope,
    PaperSessionCreateRequest,
    PaperSessionStartRequest,
    PaperSessionStopRequest,
)
from app.infrastructure.services.management import ManagementRequestContext

router = APIRouter(prefix="/paper-sessions", tags=["paper-sessions"])


def _context(
    request: Request,
    actor: OperatorActor,
    idempotency_key: str,
) -> ManagementRequestContext:
    return ManagementRequestContext(
        actor=actor,
        request_id=request.state.request_id,
        correlation_id=request.state.correlation_id,
        idempotency_key=idempotency_key,
    )


@router.post("", response_model=MutationEnvelope, status_code=status.HTTP_201_CREATED)
def create_paper_session(
    payload: PaperSessionCreateRequest,
    request: Request,
    actor: OperatorActor,
    service: CommandService,
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
) -> MutationEnvelope:
    result = service.create_paper_session(
        configuration_id=payload.configuration_id,
        opening_quote_balance=payload.opening_quote_balance,
        request_checksum=mutation_checksum(payload),
        context=_context(request, actor, idempotency_key),
    )
    return MutationEnvelope(resource=result.resource, replayed=result.replayed)


@router.post(
    "/{session_id}/start",
    response_model=MutationEnvelope,
    status_code=status.HTTP_202_ACCEPTED,
)
def start_paper_session(
    session_id: UUID,
    payload: PaperSessionStartRequest,
    request: Request,
    actor: OperatorActor,
    service: CommandService,
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
) -> MutationEnvelope:
    result = service.start_paper_session(
        session_id=session_id,
        priority=payload.priority,
        request_checksum=mutation_checksum(payload),
        context=_context(request, actor, idempotency_key),
    )
    return MutationEnvelope(resource=result.resource, replayed=result.replayed)


@router.post(
    "/{session_id}/stop",
    response_model=MutationEnvelope,
    status_code=status.HTTP_202_ACCEPTED,
)
def stop_paper_session(
    session_id: UUID,
    payload: PaperSessionStopRequest,
    request: Request,
    actor: OperatorActor,
    service: CommandService,
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
) -> MutationEnvelope:
    result = service.stop_paper_session(
        session_id=session_id,
        request_checksum=mutation_checksum(payload),
        context=_context(request, actor, idempotency_key),
    )
    return MutationEnvelope(resource=result.resource, replayed=result.replayed)


@router.get("/{session_id}")
def get_paper_session(
    session_id: UUID,
    _actor: ReaderActor,
    service: QueryService,
) -> dict[str, object]:
    return service.paper_session(session_id)


__all__ = ["router"]
