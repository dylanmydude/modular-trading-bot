"""Known-value true-range and Wilder ATR tests."""

from decimal import Decimal
from typing import Any

from app.indicators.engine import IndicatorEngine

from .conftest import EventFactory


def test_atr_14_uses_true_range_seed_then_wilder_recurrence(
    known_values: dict[str, Any],
    make_event: EventFactory,
) -> None:
    fixture = known_values["atr_14"]
    engine = IndicatorEngine()
    first = engine.update(
        make_event(0, close=Decimal("100"), high=Decimal("100"), low=Decimal("100"))
    )
    assert first.atr_14 is None

    snapshots = []
    for index, true_range in enumerate(fixture["seed_true_ranges"], start=1):
        snapshots.append(
            engine.update(
                make_event(
                    index,
                    close=Decimal("100"),
                    high=Decimal("100") + Decimal(true_range),
                    low=Decimal("100"),
                )
            )
        )

    assert all(snapshot.atr_14 is None for snapshot in snapshots[:-1])
    assert snapshots[-1].atr_14 == Decimal(fixture["seed"])

    next_true_range = Decimal(fixture["recurrence_true_range"])
    recurrence = engine.update(
        make_event(
            len(snapshots) + 1,
            close=Decimal("100"),
            high=Decimal("100") + next_true_range,
            low=Decimal("100"),
        )
    )

    assert recurrence.atr_14 == Decimal(fixture["recurrence"])
