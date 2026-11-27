"""Internal deterministic helpers shared by market-data repositories."""

import json
from hashlib import sha256
from uuid import UUID, uuid5

from app.domain.models.market_data import InstrumentId
from app.infrastructure.market_data.binance.mapper import require_version_one_instrument

DATASET_NAMESPACE = UUID("498cf21c-d993-5c90-97cf-a73111af70ab")
CHECKPOINT_NAMESPACE = UUID("7f47d01c-cee7-56f8-8a7a-dbe88cf8824c")
MEMBERSHIP_NAMESPACE = UUID("c7baf558-497d-5d60-9582-2ed4757591c7")
OBSERVATION_NAMESPACE = UUID("842f27d3-f67b-5302-b932-df84ab6e7df4")


def source_symbol(instrument: InstrumentId) -> str:
    """Keep the initial venue symbol translation inside infrastructure."""
    return require_version_one_instrument(instrument)


def stable_uuid(namespace: UUID, key: str) -> UUID:
    """Derive an application UUID for one documented natural identity."""
    if not key:
        raise ValueError("stable UUID key must not be empty")
    return uuid5(namespace, key)


def canonical_json_checksum(payload: dict[str, str | bool]) -> bytes:
    """Hash a small exact-value public payload without binary floating point."""
    serialised = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return sha256(serialised).digest()
