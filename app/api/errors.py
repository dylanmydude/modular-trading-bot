"""Stable safe API exceptions and FastAPI error rendering."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.infrastructure.services.management import (
    ManagementCommandNotFoundError,
    ManagementIdempotencyConflictError,
    ManagementInvalidStateError,
)
from app.infrastructure.services.management_queries import ManagementResourceNotFoundError


@dataclass(slots=True)
class ApiError(Exception):
    """Expected client-facing failure with a fixed safe message."""

    status_code: int
    code: str
    safe_message: str


def _body(request: Request, *, code: str, message: str) -> dict[str, object]:
    correlation_id = getattr(request.state, "correlation_id", None)
    return {
        "error": {"code": code, "message": message},
        "correlation_id": None if correlation_id is None else str(correlation_id),
    }


def unexpected_error_response(request: Request) -> JSONResponse:
    """Render an unexpected failure without exposing internal details."""
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=_body(
            request,
            code="INTERNAL_ERROR",
            message="The request could not be completed.",
        ),
    )


def install_error_handlers(app: FastAPI) -> None:
    """Install sanitised handlers without traces, secrets or database details."""

    @app.exception_handler(ApiError)
    async def expected_error(request: Request, error: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=error.status_code,
            content=_body(request, code=error.code, message=error.safe_message),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        issues: list[dict[str, Any]] = []
        for issue in error.errors():
            issues.append(
                {
                    "location": [str(item) for item in issue.get("loc", ())],
                    "type": str(issue.get("type", "invalid")),
                }
            )
        body = _body(
            request,
            code="REQUEST_VALIDATION_FAILED",
            message="Request validation failed.",
        )
        body["issues"] = issues
        return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, content=body)

    @app.exception_handler(ManagementIdempotencyConflictError)
    async def idempotency_conflict(
        request: Request, _error: ManagementIdempotencyConflictError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=_body(
                request,
                code="IDEMPOTENCY_CONFLICT",
                message="The idempotency key was already used for different input.",
            ),
        )

    @app.exception_handler(ManagementCommandNotFoundError)
    @app.exception_handler(ManagementResourceNotFoundError)
    async def not_found(request: Request, _error: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=_body(
                request,
                code="RESOURCE_NOT_FOUND",
                message="The requested resource was not found.",
            ),
        )

    @app.exception_handler(ManagementInvalidStateError)
    async def state_conflict(
        request: Request, _error: ManagementInvalidStateError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=_body(
                request,
                code="RESOURCE_STATE_CONFLICT",
                message="The resource is not in a valid state for this operation.",
            ),
        )

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, _error: Exception) -> JSONResponse:
        return unexpected_error_response(request)


__all__ = ["ApiError", "install_error_handlers", "unexpected_error_response"]
