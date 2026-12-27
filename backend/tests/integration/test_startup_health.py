"""Integration tests for startup, liveness, readiness, and DB connectivity."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.integration


async def test_liveness_and_readiness_with_postgres(client: AsyncClient) -> None:
    live = await client.get("/api/v1/health")
    assert live.status_code == 200
    assert live.json()["data"]["status"] == "ok"

    ready = await client.get("/api/v1/ready")
    assert ready.status_code == 200
    body = ready.json()
    assert body["success"] is True
    assert body["data"]["status"] == "ready"
    assert body["data"]["checks"]["database"] == "ok"
    assert body["data"]["checks"]["redis"] == "disabled"
