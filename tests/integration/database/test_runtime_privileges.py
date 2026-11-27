"""The application connection cannot administer the PostgreSQL schema."""

import os

from sqlalchemy import create_engine, text


def test_runtime_database_role_is_non_superuser_and_cannot_create_schema() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection:
            role = connection.execute(
                text(
                    """SELECT current_user AS name, rolsuper, rolcreatedb, rolcreaterole
                       FROM pg_roles WHERE rolname = current_user"""
                )
            ).one()
            assert role.name == "trading_app"
            assert not role.rolsuper
            assert not role.rolcreatedb
            assert not role.rolcreaterole
            assert not connection.scalar(
                text("SELECT has_schema_privilege(current_user, 'public', 'CREATE')")
            )
            assert not connection.scalar(
                text("SELECT pg_has_role(current_user, 'trading_migrator', 'MEMBER')")
            )
    finally:
        engine.dispose()
