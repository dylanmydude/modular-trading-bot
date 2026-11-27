"""Canonical API mutation identities and payload checksums."""

from __future__ import annotations

from hashlib import sha256
from typing import Annotated

from fastapi import Header
from pydantic import BaseModel

from app.config.canonicalisation import canonical_json_bytes

IDEMPOTENCY_KEY_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$"


async def require_idempotency_key(
    value: Annotated[
        str,
        Header(
            alias="Idempotency-Key",
            min_length=1,
            max_length=200,
            pattern=IDEMPOTENCY_KEY_PATTERN,
        ),
    ],
) -> str:
    """Require a bounded stable key on every repeatable mutation."""
    return value


def mutation_checksum(payload: BaseModel) -> str:
    """Hash one validated request using deterministic canonical JSON."""
    return sha256(canonical_json_bytes(payload)).hexdigest()


__all__ = ["mutation_checksum", "require_idempotency_key"]
