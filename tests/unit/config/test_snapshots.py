"""Tests for immutable configuration snapshot identity."""

from dataclasses import FrozenInstanceError

import pytest

from app.config.models import EffectiveConfiguration
from app.config.snapshots import ConfigurationSnapshot


def test_snapshot_has_known_stable_identity(
    effective_configuration: EffectiveConfiguration,
) -> None:
    """The fully resolved fixture produces the approved deterministic checksum."""
    snapshot = ConfigurationSnapshot.create(effective_configuration)

    assert snapshot.identity == "67c341dc693117b33781475818d656475d11632abadd2a13c6e0542ca9e9d07d"
    assert len(snapshot.checksum) == 32
    assert snapshot.canonical_configuration.startswith(b'{"data":')


def test_snapshot_is_immutable(
    effective_configuration: EffectiveConfiguration,
) -> None:
    """Snapshot content and identity cannot be replaced after creation."""
    snapshot = ConfigurationSnapshot.create(effective_configuration)

    with pytest.raises(FrozenInstanceError):
        attribute = "checksum"
        setattr(snapshot, attribute, bytes(32))
