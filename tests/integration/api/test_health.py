"""Real PostgreSQL and Alembic readiness integration test."""

import asyncio

import httpx

from app.main import create_app


async def _readiness() -> httpx.Response:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get("/health/ready")


def test_readiness_requires_reachable_current_database_and_valid_auth_config() -> None:
    response = asyncio.run(_readiness())

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {
            "configuration": "ok",
            "database": "ok",
            "migrations": "ok",
        },
    }
