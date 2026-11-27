"""Stable order identity and positive whole-candle scheduling."""

from datetime import datetime
from uuid import UUID

from app.domain.value_objects.identifiers import FillId, IntentId, OrderId
from app.domain.value_objects.time import CandleInterval, ensure_candle_open_alignment

ORDER_NAMESPACE = UUID("d625f7e1-7837-5aad-9c92-e2b4caec6475")
FILL_NAMESPACE = UUID("c407001b-ff6d-50bd-888d-34d14d12f62e")
CLIENT_ORDER_ID_PREFIX = "sim-v1-"


def stable_order_id(intent_id: IntentId) -> OrderId:
    """Derive the sole simulated order identity for an approved intent."""
    return OrderId.from_stable_key(ORDER_NAMESPACE, str(intent_id))


def stable_client_order_id(intent_id: IntentId) -> str:
    """Derive a replay-stable client order identifier from an approved intent."""
    return f"{CLIENT_ORDER_ID_PREFIX}{stable_order_id(intent_id).value.hex}"


def stable_fill_id(order_id: OrderId) -> FillId:
    """Derive the sole complete-fill identity for an order."""
    return FillId.from_stable_key(FILL_NAMESPACE, str(order_id))


def due_opening_timestamp(
    *, signal_close_timestamp: datetime, interval: CandleInterval, delay: int
) -> datetime:
    """Map candle ``t`` close to the configured future candle opening boundary."""
    ensure_candle_open_alignment(signal_close_timestamp, interval)
    if not isinstance(delay, int) or isinstance(delay, bool) or delay < 1:
        raise ValueError("execution delay must be a positive whole-candle count")
    # Candle t+1 opens at the same instant candle t closes. Each delay after the
    # default next-open boundary advances by one further whole interval.
    return signal_close_timestamp + interval.duration * (delay - 1)
