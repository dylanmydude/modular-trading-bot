"""SQLAlchemy session factory construction."""

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

SessionFactory = sessionmaker[Session]


def create_session_factory(engine: Engine) -> SessionFactory:
    """Create explicit-transaction sessions for application composition."""
    return sessionmaker(bind=engine, class_=Session, autoflush=False, expire_on_commit=False)
