"""Authenticated reconciliation and durable kill-switch operations."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status

from app.api.dependencies import (
    KillService,
    OperatorActor,
    QueryService,
    ReaderActor,
    ReconcileService,
)
from app.api.errors import ApiError
from app.api.idempotency import mutation_checksum, require_idempotency_key
from app.api.schemas import (
    KillActionRequest,
    KillActivationRequest,
    MutationEnvelope,
    ReconciliationTriggerRequest,
)
from app.infrastructure.services.management import ManagementRequestContext

router = APIRouter(prefix="/portfolios/{portfolio_id}", tags=["safety"])


def _context(request: Request, actor: OperatorActor, key: str) -> ManagementRequestContext:
    return ManagementRequestContext(
        actor=actor,
        request_id=request.state.request_id,
        correlation_id=request.state.correlation_id,
        idempotency_key=key,
    )


@router.post("/reconciliations")
def trigger_reconciliation(
    portfolio_id: UUID,
    payload: ReconciliationTriggerRequest,
    request: Request,
    actor: OperatorActor,
    service: ReconcileService,
    key: Annotated[str, Depends(require_idempotency_key)],
) -> dict[str, object]:
    result = service.reconcile(
        portfolio_id=portfolio_id,
        trigger="MANUAL",
        key=f"manual:{actor.actor_id}:{key}",
        allow_projection_repair=payload.repair_safe_projections,
        request_context=_context(request, actor, key),
        request_checksum=mutation_checksum(payload),
    )
    return {
        "reconciliation_run_id": str(result.run_id),
        "status": result.status,
        "ledger_cut": result.ledger_cut,
        "repaired": result.repaired,
        "discrepancy_codes": [item.code for item in result.findings],
    }


@router.get("/reconciliations/latest")
def latest_reconciliation(
    portfolio_id: UUID, _actor: ReaderActor, service: QueryService
) -> dict[str, object]:
    return service.reconciliation(portfolio_id)


@router.get("/reconciliations/{run_id}")
def inspect_reconciliation(
    portfolio_id: UUID, run_id: UUID, _actor: ReaderActor, service: QueryService
) -> dict[str, object]:
    return service.reconciliation(portfolio_id, run_id=run_id)


@router.get("/kill-switch")
def kill_state(portfolio_id: UUID, _actor: ReaderActor, service: QueryService) -> dict[str, object]:
    return service.kill_switch(portfolio_id)


@router.post("/kill-switch/activate", response_model=MutationEnvelope)
def activate(
    portfolio_id: UUID,
    payload: KillActivationRequest,
    request: Request,
    actor: OperatorActor,
    service: KillService,
    key: Annotated[str, Depends(require_idempotency_key)],
) -> MutationEnvelope:
    result = service.activate(
        portfolio_id,
        payload.reason_code,
        payload.reason,
        mutation_checksum(payload),
        _context(request, actor, key),
    )
    return MutationEnvelope(resource=result.resource, replayed=result.replayed)


@router.post("/kill-switch/acknowledge", response_model=MutationEnvelope)
def acknowledge(
    portfolio_id: UUID,
    payload: KillActionRequest,
    request: Request,
    actor: OperatorActor,
    service: KillService,
    key: Annotated[str, Depends(require_idempotency_key)],
) -> MutationEnvelope:
    result = service.acknowledge(
        portfolio_id, payload.reason, mutation_checksum(payload), _context(request, actor, key)
    )
    return MutationEnvelope(resource=result.resource, replayed=result.replayed)


@router.post("/kill-switch/reset-request", response_model=MutationEnvelope)
def request_reset(
    portfolio_id: UUID,
    payload: KillActionRequest,
    request: Request,
    actor: OperatorActor,
    service: KillService,
    key: Annotated[str, Depends(require_idempotency_key)],
) -> MutationEnvelope:
    result = service.request_reset(
        portfolio_id, payload.reason, mutation_checksum(payload), _context(request, actor, key)
    )
    return MutationEnvelope(resource=result.resource, replayed=result.replayed)


@router.post("/kill-switch/reset-approve", response_model=MutationEnvelope)
def approve_reset(
    portfolio_id: UUID,
    payload: KillActionRequest,
    request: Request,
    actor: OperatorActor,
    service: KillService,
    key: Annotated[str, Depends(require_idempotency_key)],
) -> MutationEnvelope:
    result = service.approve_reset(
        portfolio_id, payload.reason, mutation_checksum(payload), _context(request, actor, key)
    )
    if result.resource.get("event_type") == "RESET_REJECTED":
        raise ApiError(
            status.HTTP_409_CONFLICT,
            "RESET_SAFETY_FAILED",
            "Reset safety checks failed; the kill switch remains active.",
        )
    return MutationEnvelope(resource=result.resource, replayed=result.replayed)


@router.post("/kill-switch/reset-reject", response_model=MutationEnvelope)
def reject_reset(
    portfolio_id: UUID,
    payload: KillActionRequest,
    request: Request,
    actor: OperatorActor,
    service: KillService,
    key: Annotated[str, Depends(require_idempotency_key)],
) -> MutationEnvelope:
    result = service.reject_reset(
        portfolio_id, payload.reason, mutation_checksum(payload), _context(request, actor, key)
    )
    return MutationEnvelope(resource=result.resource, replayed=result.replayed)


__all__ = ["router"]
