"""Request correlation context propagated through structured logs."""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from uuid import UUID, uuid4

request_id_context: ContextVar[UUID | None] = ContextVar("request_id", default=None)
correlation_id_context: ContextVar[UUID | None] = ContextVar("correlation_id", default=None)
actor_id_context: ContextVar[str | None] = ContextVar("actor_id", default=None)


@dataclass(frozen=True, slots=True)
class RequestContextTokens:
    """Tokens needed to restore context after one request."""

    request_id: Token[UUID | None]
    correlation_id: Token[UUID | None]
    actor_id: Token[str | None]


def bind_request_context(
    *, correlation_id: UUID | None = None, actor_id: str | None = None
) -> tuple[UUID, UUID, RequestContextTokens]:
    """Bind fresh request identity and caller-supplied or generated correlation identity."""
    request_id = uuid4()
    correlation = correlation_id or uuid4()
    tokens = RequestContextTokens(
        request_id=request_id_context.set(request_id),
        correlation_id=correlation_id_context.set(correlation),
        actor_id=actor_id_context.set(actor_id),
    )
    return request_id, correlation, tokens


def set_actor(actor_id: str) -> Token[str | None]:
    """Add the authenticated actor to the current request context."""
    return actor_id_context.set(actor_id)


def reset_actor(token: Token[str | None]) -> None:
    """Restore the preceding actor context."""
    actor_id_context.reset(token)


def reset_request_context(tokens: RequestContextTokens) -> None:
    """Restore all context variables after request completion."""
    actor_id_context.reset(tokens.actor_id)
    correlation_id_context.reset(tokens.correlation_id)
    request_id_context.reset(tokens.request_id)


__all__ = [
    "actor_id_context",
    "bind_request_context",
    "correlation_id_context",
    "request_id_context",
    "reset_actor",
    "reset_request_context",
    "set_actor",
]
