"""Rollback-isolated completed-backtest report fixtures."""

import os
from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.backtesting.orchestrator import BacktestOrchestrator
from app.infrastructure.database.session import SessionFactory
from tests.fixtures.backtesting.builders import (
    BacktestDatabaseHarness,
    create_backtest_harness,
)


@pytest.fixture
def reporting_harness() -> Iterator[BacktestDatabaseHarness]:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    with engine.connect() as connection:
        outer = connection.begin()
        connection.execute(text("SET LOCAL TIME ZONE 'UTC'"))
        factory: SessionFactory = sessionmaker(
            bind=connection,
            class_=Session,
            autoflush=False,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        harness = create_backtest_harness(
            connection=connection,
            session_factory=factory,
            key=uuid4().hex,
        )
        try:
            yield harness
        finally:
            if outer.is_active:
                outer.rollback()
    engine.dispose()


@pytest.fixture
def completed_reporting_harness(
    reporting_harness: BacktestDatabaseHarness,
) -> BacktestDatabaseHarness:
    BacktestOrchestrator(
        session_factory=reporting_harness.session_factory
    ).run(reporting_harness.run_id)
    return reporting_harness
