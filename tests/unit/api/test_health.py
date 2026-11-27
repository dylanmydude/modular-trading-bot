"""Tests for the API liveness endpoint."""

import asyncio

import httpx

from app.main import app


async def request_liveness() -> httpx.Response:
    """Request the liveness route through the ASGI interface."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get("/health/live")


def test_liveness_endpoint() -> None:
    """The endpoint reports a stable healthy process response."""
    response = asyncio.run(request_liveness())

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
