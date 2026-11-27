"""FastAPI management application composition root."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from time import monotonic
from uuid import UUID

from fastapi import FastAPI, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import Engine

from app.api.auth import ManagementAuthenticator
from app.api.errors import install_error_handlers, unexpected_error_response
from app.api.routes.backtests import router as backtests_router
from app.api.routes.configurations import router as configurations_router
from app.api.routes.datasets import router as datasets_router
from app.api.routes.health import router as health_router
from app.api.routes.jobs import router as jobs_router
from app.api.routes.metrics import router as metrics_router
from app.api.routes.paper_sessions import router as paper_sessions_router
from app.api.routes.portfolios import router as portfolios_router
from app.api.routes.reports import router as reports_router
from app.api.routes.safety import router as safety_router
from app.config.settings import Settings
from app.infrastructure.database.engine import create_database_engine
from app.infrastructure.database.session import create_session_factory
from app.infrastructure.services.kill_switch import KillSwitchService
from app.infrastructure.services.management import ManagementCommandService
from app.infrastructure.services.management_queries import ManagementQueryService
from app.infrastructure.services.reconciliation import ReconciliationService
from app.observability.context import bind_request_context, reset_request_context
from app.observability.health import ReadinessService
from app.observability.logging import configure_logging
from app.observability.metrics import MetricsRegistry

LOGGER = logging.getLogger(__name__)


def create_app(
    *,
    settings: Settings | None = None,
    engine: Engine | None = None,
    authenticator: ManagementAuthenticator | None = None,
    command_service: ManagementCommandService | None = None,
    query_service: ManagementQueryService | None = None,
    readiness_service: ReadinessService | None = None,
    metrics: MetricsRegistry | None = None,
) -> FastAPI:
    """Compose the API while allowing dependency replacement in focused tests."""
    process_settings = settings or Settings()
    database_engine = engine or create_database_engine(
        process_settings.database_url.get_secret_value()
    )
    auth = authenticator or ManagementAuthenticator(
        read_token=process_settings.management_read_token,
        operator_token=process_settings.management_operator_token,
        read_actor=process_settings.management_read_actor,
        operator_actor=process_settings.management_operator_actor,
    )
    session_factory = create_session_factory(database_engine)
    command = command_service or ManagementCommandService(session_factory)
    query = query_service or ManagementQueryService(session_factory)
    readiness = readiness_service or ReadinessService(database_engine, auth)
    metric_registry = metrics or MetricsRegistry()

    configure_logging()
    application = FastAPI(title="Modular Trading Bot", version="0.1.0")
    application.state.authenticator = auth
    application.state.command_service = command
    application.state.query_service = query
    application.state.readiness_service = readiness
    application.state.metrics = metric_registry
    application.state.kill_switch_service = KillSwitchService(
        session_factory, metrics=metric_registry
    )
    application.state.reconciliation_service = ReconciliationService(
        session_factory, metrics=metric_registry
    )

    install_error_handlers(application)

    @application.middleware("http")
    async def correlated_requests(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        started = monotonic()
        supplied = request.headers.get("X-Correlation-ID")
        try:
            correlation_id = None if supplied is None else UUID(supplied)
        except ValueError:
            correlation_id = None
            invalid_correlation = True
        else:
            invalid_correlation = False
        request_id, correlation, tokens = bind_request_context(correlation_id=correlation_id)
        request.state.request_id = request_id
        request.state.correlation_id = correlation
        try:
            if invalid_correlation:
                response: Response = JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={
                        "error": {
                            "code": "INVALID_CORRELATION_ID",
                            "message": "X-Correlation-ID must be a UUID.",
                        },
                        "correlation_id": str(correlation),
                    },
                )
            else:
                try:
                    response = await call_next(request)
                except Exception:
                    LOGGER.exception("api.request.failed")
                    response = unexpected_error_response(request)
            response.headers["X-Request-ID"] = str(request_id)
            response.headers["X-Correlation-ID"] = str(correlation)
            metric_registry.increment("api_requests_total")
            if response.status_code >= 400:
                metric_registry.increment("api_request_failures_total")
            LOGGER.info(
                "api.request.completed",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": response.status_code,
                    "duration_ms": round((monotonic() - started) * 1000, 3),
                },
            )
            return response
        finally:
            reset_request_context(tokens)

    application.include_router(health_router, prefix="/health", tags=["health"])
    api_prefix = "/api/v1"
    application.include_router(configurations_router, prefix=api_prefix)
    application.include_router(datasets_router, prefix=api_prefix)
    application.include_router(jobs_router, prefix=api_prefix)
    application.include_router(backtests_router, prefix=api_prefix)
    application.include_router(portfolios_router, prefix=api_prefix)
    application.include_router(reports_router, prefix=api_prefix)
    application.include_router(metrics_router, prefix=api_prefix)
    application.include_router(paper_sessions_router, prefix=api_prefix)
    application.include_router(safety_router, prefix=api_prefix)
    return application


app = create_app()


__all__ = ["app", "create_app"]
