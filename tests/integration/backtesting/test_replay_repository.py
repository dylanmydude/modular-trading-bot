"""Sealed replay repository and future-data isolation tests."""

from dataclasses import fields
from datetime import timedelta

from app.infrastructure.repositories.backtesting.replay import (
    SqlAlchemySealedReplayRepository,
)
from tests.fixtures.backtesting.builders import START, BacktestDatabaseHarness


def test_repository_orders_instruments_and_returns_open_only_projection(
    backtest_repository_harness: BacktestDatabaseHarness,
) -> None:
    repository = SqlAlchemySealedReplayRepository(
        backtest_repository_harness.session_factory
    )
    boundary = START + timedelta(minutes=15)

    closes = repository.completed_close_batch(
        backtest_repository_harness.dataset_id,
        boundary,
    )
    openings = repository.executable_open_batch(
        backtest_repository_harness.dataset_id,
        boundary,
    )

    assert tuple(str(item.event.instrument) for item in closes) == (
        "BTC/USDT",
        "ETH/USDT",
    )
    assert tuple(str(item.instrument) for item in openings) == (
        "BTC/USDT",
        "ETH/USDT",
    )
    assert {item.name for item in fields(openings[0])}.isdisjoint(
        {"high", "low", "close", "volume"}
    )
    assert openings[0].historical_candle_id != closes[0].candle_id


def test_sealed_dataset_identity_and_membership_are_stable(
    backtest_repository_harness: BacktestDatabaseHarness,
) -> None:
    repository = SqlAlchemySealedReplayRepository(
        backtest_repository_harness.session_factory
    )

    first = repository.require_sealed(backtest_repository_harness.dataset_id)
    second = repository.require_sealed(backtest_repository_harness.dataset_id)

    assert first == second
    assert tuple(map(str, first.instruments)) == ("BTC/USDT", "ETH/USDT")
    assert len(first.checksum) == 32
