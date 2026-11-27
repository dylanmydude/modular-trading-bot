"""Canonical configuration serialisation and SHA-256 identity."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from hashlib import sha256
from uuid import UUID

from pydantic import BaseModel

type CanonicalScalar = str | int | bool | None
type CanonicalValue = CanonicalScalar | list[CanonicalValue] | dict[str, CanonicalValue]

_CREDENTIAL_KEY_FRAGMENTS = (
    "apikey",
    "credential",
    "password",
    "privatekey",
    "secret",
    "token",
)


def _normalise_key(key: str) -> str:
    return "".join(character for character in key.lower() if character.isalnum())


def _decimal_text(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("canonical configuration cannot contain non-finite Decimal values")
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def canonicalise(value: object) -> CanonicalValue:
    """Convert supported immutable values into deterministic JSON-compatible data."""
    if isinstance(value, BaseModel):
        return canonicalise(value.model_dump(mode="python"))
    if isinstance(value, Decimal):
        return _decimal_text(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("canonical timestamps must be timezone-aware UTC")
        if value.utcoffset() != timedelta(0):
            raise ValueError("canonical timestamps must use UTC")
        utc_value = value.astimezone(UTC)
        return utc_value.isoformat(timespec="microseconds").replace("+00:00", "Z")
    if isinstance(value, Enum):
        return canonicalise(value.value)
    if isinstance(value, float):
        raise TypeError("binary floating point is forbidden in canonical configuration")
    if value is None or isinstance(value, str | int | bool):
        return value
    if isinstance(value, Mapping):
        canonical_mapping: dict[str, CanonicalValue] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("canonical configuration keys must be strings")
            normalised_key = _normalise_key(key)
            if any(fragment in normalised_key for fragment in _CREDENTIAL_KEY_FRAGMENTS):
                raise ValueError("credential-shaped fields must not enter configuration snapshots")
            canonical_mapping[key] = canonicalise(item)
        return canonical_mapping
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [canonicalise(item) for item in value]
    raise TypeError(f"unsupported canonical configuration value: {type(value).__name__}")


def canonical_json_bytes(value: object) -> bytes:
    """Serialise a value into stable UTF-8 canonical JSON bytes."""
    canonical_value = canonicalise(value)
    return json.dumps(
        canonical_value,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def configuration_checksum(value: object) -> bytes:
    """Return the 32-byte SHA-256 content identity."""
    return sha256(canonical_json_bytes(value)).digest()
