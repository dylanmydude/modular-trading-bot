"""PostgreSQL engine construction with UTC sessions."""

from typing import Any

from sqlalchemy import Engine, create_engine, event


def create_database_engine(database_url: str, *, echo: bool = False) -> Engine:
    """Create the version-one SQLAlchemy engine without opening a transaction."""
    if not database_url.startswith("postgresql+psycopg://"):
        raise ValueError("database URL must use PostgreSQL through Psycopg 3")
    engine = create_engine(database_url, echo=echo, pool_pre_ping=True)

    @event.listens_for(engine, "connect")
    def set_utc_session(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("SET TIME ZONE 'UTC'")
        finally:
            cursor.close()

    return engine
