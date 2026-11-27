"""Immutable reproducible effective-configuration snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256

from app.config.canonicalisation import canonical_json_bytes
from app.config.models import EffectiveConfiguration


@dataclass(frozen=True, slots=True)
class ConfigurationSnapshot:
    """Canonical configuration bytes and their stable SHA-256 identity."""

    effective_configuration: EffectiveConfiguration
    canonical_configuration: bytes
    checksum: bytes

    def __post_init__(self) -> None:
        expected_canonical = canonical_json_bytes(self.effective_configuration)
        if self.canonical_configuration != expected_canonical:
            raise ValueError("canonical configuration does not match the effective configuration")
        if len(self.checksum) != 32 or self.checksum != sha256(expected_canonical).digest():
            raise ValueError("configuration checksum is invalid")

    @classmethod
    def create(cls, configuration: EffectiveConfiguration) -> ConfigurationSnapshot:
        """Create a deterministic immutable snapshot."""
        if not isinstance(configuration, EffectiveConfiguration):
            raise TypeError("configuration must be an EffectiveConfiguration")
        canonical = canonical_json_bytes(configuration)
        return cls(
            effective_configuration=configuration,
            canonical_configuration=canonical,
            checksum=sha256(canonical).digest(),
        )

    @property
    def identity(self) -> str:
        """Expose the lower-case hexadecimal content identity."""
        return self.checksum.hex()
