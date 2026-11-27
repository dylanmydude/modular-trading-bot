import os
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.backtesting.configuration import RuntimeConfiguration
from tests.fixtures.paper_trading.builders import create_paper_configuration

NOW = datetime(2024, 1, 1, 12, 7, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class PaperRepositoryHarness:
    engine: Engine
    connection: Connection
    session_factory: SessionFactory
    configuration: RuntimeConfiguration
    key: str


@pytest.fixture
def paper_repository_harness() -> Iterator[PaperRepositoryHarness]:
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
        key = uuid4().hex
        configuration = create_paper_configuration(
            connection=connection,
            session_factory=factory,
            key=key,
            created_at=NOW,
        )
        try:
            yield PaperRepositoryHarness(
                engine=engine,
                connection=connection,
                session_factory=factory,
                configuration=configuration,
                key=key,
            )
        finally:
            if outer.is_active:
                outer.rollback()
    engine.dispose()


__all__ = ["NOW", "PaperRepositoryHarness", "paper_repository_harness"]
