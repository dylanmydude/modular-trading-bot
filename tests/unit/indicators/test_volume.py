"""Previous-volume window boundary tests."""

from decimal import Decimal
from typing import Any

from app.indicators.engine import IndicatorEngine

from .conftest import EventFactory


def test_previous_20_average_excludes_current_candle(
    known_values: dict[str, Any],
    make_event: EventFactory,
) -> None:
    fixture = known_values["volume_20"]
    engine = IndicatorEngine()
    snapshots = [
        engine.update(make_event(index, volume=Decimal(volume)))
        for index, volume in enumerate(fixture["previous_volumes"])
    ]

    assert all(snapshot.previous_volume_average_20 is None for snapshot in snapshots)

    current = engine.update(
        make_event(
            len(snapshots),
            volume=Decimal(fixture["excluded_current_volume"]),
        )
    )
    assert current.previous_volume_average_20 == Decimal(fixture["average"])

    following = engine.update(make_event(len(snapshots) + 1, volume=Decimal("1")))
    assert following.previous_volume_average_20 == Decimal(fixture["next_average"])
