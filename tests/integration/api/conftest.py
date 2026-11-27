"""Rollback-isolated management API composition over accepted persistence."""

from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from app.api.auth import ManagementAuthenticator
from app.infrastructure.services.management import ManagementCommandService
from app.infrastructure.services.management_queries import ManagementQueryService
from app.main import create_app
from app.observability.health import ReadinessResult
from tests.integration.portfolio.conftest import PortfolioHarness, portfolio_harness

READ_TOKEN = "integration-read-token"
OPERATOR_TOKEN = "integration-operator-token"


class _Ready:
    def check(self) -> ReadinessResult:
        return ReadinessResult(
            True,
            {"configuration": "ok", "database": "ok", "migrations": "ok"},
        )


@dataclass(frozen=True, slots=True)
class ApiHarness:
    app: FastAPI
    portfolio: PortfolioHarness


@pytest.fixture
def api_harness(portfolio_harness: PortfolioHarness) -> Iterator[ApiHarness]:
    authenticator = ManagementAuthenticator(
        read_token=SecretStr(READ_TOKEN),
        operator_token=SecretStr(OPERATOR_TOKEN),
        read_actor="integration-reader",
        operator_actor="integration-operator",
    )
    application = create_app(authenticator=authenticator)
    application.state.command_service = ManagementCommandService(
        portfolio_harness.session_factory
    )
    application.state.query_service = ManagementQueryService(
        portfolio_harness.session_factory
    )
    application.state.readiness_service = _Ready()
    yield ApiHarness(application, portfolio_harness)


__all__ = [
    "OPERATOR_TOKEN",
    "READ_TOKEN",
    "ApiHarness",
    "api_harness",
    "portfolio_harness",
]
