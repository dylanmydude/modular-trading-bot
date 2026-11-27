"""Tests for deterministic configuration canonicalisation."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.config.canonicalisation import canonical_json_bytes, configuration_checksum


def test_canonical_json_has_stable_order_and_decimal_text() -> None:
    """Key order and insignificant Decimal zeroes do not change identity."""
    first = {
        "rate": Decimal("0.5000"),
        "mode": "paper",
        "nested": {"count": 2},
    }
    second = {
        "nested": {"count": 2},
        "mode": "paper",
        "rate": Decimal("0.5"),
    }

    expected = b'{"mode":"paper","nested":{"count":2},"rate":"0.5"}'
    assert canonical_json_bytes(first) == expected
    assert canonical_json_bytes(second) == expected
    assert configuration_checksum(first) == configuration_checksum(second)


def test_canonical_timestamp_is_explicit_utc() -> None:
    """UTC instants have one deterministic microsecond representation."""
    assert canonical_json_bytes(datetime(2026, 1, 2, 3, 4, tzinfo=UTC)) == (
        b'"2026-01-02T03:04:00.000000Z"'
    )


@pytest.mark.parametrize(
    "value",
    [
        {"fee": 0.001},
        {"api-key": "forbidden"},
        {"nested": {"database_password": "forbidden"}},
        datetime(2026, 1, 2, 3, 4),
    ],
)
def test_unsafe_canonical_values_fail_closed(value: object) -> None:
    """Floats, credentials and naive timestamps never enter snapshots."""
    with pytest.raises((TypeError, ValueError)):
        canonical_json_bytes(value)
