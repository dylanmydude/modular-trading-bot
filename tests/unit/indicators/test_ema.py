"""Known-value EMA seed and recurrence tests."""

from decimal import Decimal
from typing import Any

from app.indicators.engine import IndicatorEngine

from .conftest import EventFactory


def test_ema_9_uses_sma_seed_then_exact_recurrence(
    known_values: dict[str, Any],
    make_event: EventFactory,
) -> None:
    fixture = known_values["ema_9"]
    engine = IndicatorEngine()
    snapshots = [
        engine.update(make_event(index, close=Decimal(close)))
        for index, close in enumerate(fixture["seed_closes"])
    ]

    assert all(snapshot.ema_9 is None for snapshot in snapshots[:-1])
    assert snapshots[-1].ema_9 == Decimal(fixture["seed"])
    assert snapshots[-1].previous_ema_9 is None

    recurrence = engine.update(
        make_event(len(snapshots), close=Decimal(fixture["recurrence_close"]))
    )

    assert recurrence.previous_ema_9 == Decimal(fixture["seed"])
    assert recurrence.ema_9 == Decimal(fixture["recurrence"])


def test_ema_21_uses_sma_seed_then_exact_recurrence(
    known_values: dict[str, Any],
    make_event: EventFactory,
) -> None:
    fixture = known_values["ema_21"]
    engine = IndicatorEngine()
    snapshots = [
        engine.update(make_event(index, close=Decimal(close)))
        for index, close in enumerate(fixture["seed_closes"])
    ]

    assert all(snapshot.ema_21 is None for snapshot in snapshots[:-1])
    assert snapshots[-1].ema_21 == Decimal(fixture["seed"])
    assert snapshots[-1].previous_ema_21 is None

    recurrence = engine.update(
        make_event(len(snapshots), close=Decimal(fixture["recurrence_close"]))
    )

    assert recurrence.previous_ema_21 == Decimal(fixture["seed"])
    assert recurrence.ema_21 == Decimal(fixture["recurrence"])
