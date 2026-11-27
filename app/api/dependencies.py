"""FastAPI dependency boundary for authentication and application services."""

from __future__ import annotations

from typing import Annotated, cast

from fastapi import Depends, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.api.auth import AuthenticatedActor, ManagementAuthenticator, ManagementRole
from app.api.errors import ApiError
from app.infrastructure.services.kill_switch import KillSwitchService
from app.infrastructure.services.management import ManagementCommandService
from app.infrastructure.services.management_queries import ManagementQueryService
from app.infrastructure.services.reconciliation import ReconciliationService
from app.observability.context import set_actor
from app.observability.health import ReadinessService
from app.observability.metrics import MetricsRegistry

_bearer = HTTPBearer(auto_error=False)


def get_authenticator(request: Request) -> ManagementAuthenticator:
    return cast(ManagementAuthenticator, request.app.state.authenticator)


async def authenticated_actor(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    authenticator: Annotated[ManagementAuthenticator, Depends(get_authenticator)],
) -> AuthenticatedActor:
    """Require one valid bearer token for every non-health request."""
    actor = None
    if credentials is not None and credentials.scheme.lower() == "bearer":
        actor = authenticator.authenticate(credentials.credentials)
    if actor is None:
        raise ApiError(
            status.HTTP_401_UNAUTHORIZED,
            "AUTHENTICATION_REQUIRED",
            "Valid management authentication is required.",
        )
    request.state.actor = actor
    set_actor(actor.actor_id)
    return actor


async def operator_actor(
    actor: Annotated[AuthenticatedActor, Depends(authenticated_actor)],
) -> AuthenticatedActor:
    """Require the operator role for a state-changing operation."""
    if actor.role is not ManagementRole.OPERATOR:
        raise ApiError(
            status.HTTP_403_FORBIDDEN,
            "OPERATOR_PERMISSION_REQUIRED",
            "Operator permission is required.",
        )
    return actor


def get_command_service(request: Request) -> ManagementCommandService:
    return cast(ManagementCommandService, request.app.state.command_service)


def get_query_service(request: Request) -> ManagementQueryService:
    return cast(ManagementQueryService, request.app.state.query_service)


def get_readiness_service(request: Request) -> ReadinessService:
    return cast(ReadinessService, request.app.state.readiness_service)


def get_metrics(request: Request) -> MetricsRegistry:
    return cast(MetricsRegistry, request.app.state.metrics)


def get_kill_switch_service(request: Request) -> KillSwitchService:
    return cast(KillSwitchService, request.app.state.kill_switch_service)


def get_reconciliation_service(request: Request) -> ReconciliationService:
    return cast(ReconciliationService, request.app.state.reconciliation_service)


ReaderActor = Annotated[AuthenticatedActor, Depends(authenticated_actor)]
OperatorActor = Annotated[AuthenticatedActor, Depends(operator_actor)]
CommandService = Annotated[ManagementCommandService, Depends(get_command_service)]
QueryService = Annotated[ManagementQueryService, Depends(get_query_service)]
KillService = Annotated[KillSwitchService, Depends(get_kill_switch_service)]
ReconcileService = Annotated[ReconciliationService, Depends(get_reconciliation_service)]


__all__ = [
    "CommandService",
    "KillService",
    "OperatorActor",
    "QueryService",
    "ReaderActor",
    "ReconcileService",
    "get_metrics",
    "get_readiness_service",
]
