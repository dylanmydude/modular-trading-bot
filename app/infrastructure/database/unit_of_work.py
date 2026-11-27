"""Minimal explicit SQLAlchemy transaction boundary."""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy.orm import Session

from app.infrastructure.database.session import SessionFactory


@contextmanager
def unit_of_work(session_factory: SessionFactory) -> Iterator[Session]:
    """Yield one session inside an explicit commit-or-rollback transaction."""
    with session_factory() as session, session.begin():
        yield session
