"""Database and migration-aware API readiness checks."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text

from app.api.auth import ManagementAuthenticator


@dataclass(frozen=True, slots=True)
class ReadinessResult:
    """Safe readiness response with no internal failure detail."""

    ready: bool
    checks: dict[str, str]


class ReadinessService:
    """Fail closed unless authentication, PostgreSQL and migrations are ready."""

    def __init__(
        self,
        engine: Engine,
        authenticator: ManagementAuthenticator,
        *,
        alembic_ini: Path = Path("alembic.ini"),
    ) -> None:
        self._engine = engine
        self._authenticator = authenticator
        self._alembic_ini = alembic_ini

    def check(self) -> ReadinessResult:
        """Read process dependencies without exposing exception text."""
        checks = {
            "configuration": "ok" if self._authenticator.configured else "unavailable",
            "database": "unavailable",
            "migrations": "unavailable",
        }
        try:
            with self._engine.connect() as connection:
                connection.execute(text("SELECT 1"))
                checks["database"] = "ok"
                current_heads = set(MigrationContext.configure(connection).get_current_heads())
            config = Config(str(self._alembic_ini))
            expected_heads = set(ScriptDirectory.from_config(config).get_heads())
            checks["migrations"] = "ok" if current_heads == expected_heads else "outdated"
        except Exception:  # readiness is deliberately safe and fail-closed
            pass
        ready = all(value == "ok" for value in checks.values())
        return ReadinessResult(ready=ready, checks=checks)


__all__ = ["ReadinessResult", "ReadinessService"]
