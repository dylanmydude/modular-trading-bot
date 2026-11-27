"""Queued historical backtest submission and state inspection routes."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status

from app.api.dependencies import CommandService, OperatorActor, QueryService, ReaderActor
from app.api.idempotency import mutation_checksum, require_idempotency_key
from app.api.schemas import BacktestSubmitRequest, MutationEnvelope, ReportSubmitRequest
from app.infrastructure.services.management import ManagementRequestContext

router = APIRouter(prefix="/backtests", tags=["backtests"])
PageLimit = Annotated[int, Query(ge=1, le=200)]
PageOffset = Annotated[int, Query(ge=0)]


@router.post("", response_model=MutationEnvelope, status_code=status.HTTP_202_ACCEPTED)
def submit_backtest(
    payload: BacktestSubmitRequest,
    request: Request,
    actor: OperatorActor,
    service: CommandService,
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
) -> MutationEnvelope:
    result = service.submit_backtest(
        configuration_id=payload.configuration_id,
        opening_quote_balance=payload.opening_quote_balance,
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


@router.get("/{run_id}")
def get_backtest(run_id: UUID, _actor: ReaderActor, service: QueryService) -> dict[str, object]:
    return service.backtest(run_id)


@router.post(
    "/{run_id}/reports",
    response_model=MutationEnvelope,
    status_code=status.HTTP_202_ACCEPTED,
)
def submit_report(
    run_id: UUID,
    payload: ReportSubmitRequest,
    request: Request,
    actor: OperatorActor,
    service: CommandService,
    idempotency_key: Annotated[str, Depends(require_idempotency_key)],
) -> MutationEnvelope:
    result = service.submit_report(
        run_id=run_id,
        report_format=payload.report_format,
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


@router.get("/{run_id}/reports")
def list_reports(
    run_id: UUID,
    _actor: ReaderActor,
    service: QueryService,
    limit: PageLimit = 100,
    offset: PageOffset = 0,
) -> dict[str, object]:
    return service.reports(run_id, limit=limit, offset=offset)


@router.get("/{run_id}/evaluations")
def list_evaluations(
    run_id: UUID,
    _actor: ReaderActor,
    service: QueryService,
    limit: PageLimit = 100,
    offset: PageOffset = 0,
) -> dict[str, object]:
    return service.evaluations(run_id, limit=limit, offset=offset)


@router.get("/{run_id}/intents")
def list_intents(
    run_id: UUID,
    _actor: ReaderActor,
    service: QueryService,
    limit: PageLimit = 100,
    offset: PageOffset = 0,
) -> dict[str, object]:
    return service.intents(run_id, limit=limit, offset=offset)


@router.get("/{run_id}/risk-decisions")
def list_risk_decisions(
    run_id: UUID,
    _actor: ReaderActor,
    service: QueryService,
    limit: PageLimit = 100,
    offset: PageOffset = 0,
) -> dict[str, object]:
    return service.risk_decisions(run_id, limit=limit, offset=offset)


@router.get("/{run_id}/orders")
def list_orders(
    run_id: UUID,
    _actor: ReaderActor,
    service: QueryService,
    limit: PageLimit = 100,
    offset: PageOffset = 0,
) -> dict[str, object]:
    return service.orders(run_id, limit=limit, offset=offset)


@router.get("/{run_id}/fills")
def list_fills(
    run_id: UUID,
    _actor: ReaderActor,
    service: QueryService,
    limit: PageLimit = 100,
    offset: PageOffset = 0,
) -> dict[str, object]:
    return service.fills(run_id, limit=limit, offset=offset)
