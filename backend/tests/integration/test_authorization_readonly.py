"""Integration tests for authorization, RBAC, and strict read-only API enforcement."""

from __future__ import annotations

import pytest
from app.core.security import hash_password
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.integration


async def test_unauthenticated_requests_rejected(client: AsyncClient) -> None:
    for method, path in [
        ("GET", "/api/v1/auth/me"),
        ("GET", "/api/v1/settings"),
        ("GET", "/api/v1/connections"),
        ("GET", "/api/v1/providers"),
        ("GET", "/api/v1/audit/events"),
        ("GET", "/api/v1/audit/verify"),
        ("GET", "/api/v1/system/info"),
        ("GET", "/api/v1/system/config"),
    ]:
        resp = await client.request(method, path)
        assert resp.status_code == 401, f"{method} {path} expected 401, got {resp.status_code}"


async def test_viewer_cannot_access_owner_only_routes(client: AsyncClient, db_engine: AsyncEngine) -> None:
    # Bootstrap owner first, then seed a viewer account directly.
    await client.post(
        "/api/v1/auth/bootstrap",
        json={"email": "owner@riaan.local", "display_name": "Owner", "password": "OwnerPassword!2026"},
    )
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO users (id, email, display_name, password_hash, role, is_active, created_at, updated_at) "
                "VALUES (gen_random_uuid(), 'viewer@riaan.local', 'Viewer', :pw, 'viewer', true, NOW(), NOW())"
            ),
            {"pw": hash_password("ViewerPassword!2026")},
        )
    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "viewer@riaan.local", "password": "ViewerPassword!2026"},
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['data']['access_token']}"}

    # Viewer can read own profile, settings, and provider list.
    assert (await client.get("/api/v1/auth/me", headers=headers)).status_code == 200
    assert (await client.get("/api/v1/providers", headers=headers)).status_code == 200

    # Viewer is blocked from owner-only endpoints.
    assert (await client.get("/api/v1/audit/events", headers=headers)).status_code == 403
    assert (await client.get("/api/v1/audit/verify", headers=headers)).status_code == 403
    assert (await client.get("/api/v1/system/config", headers=headers)).status_code == 403
    assert (
        await client.post(
            "/api/v1/connections",
            headers=headers,
            json={"broker_code": "groww", "label": "main", "capabilities": ["holdings.read"]},
        )
    ).status_code == 403


async def test_readonly_policy_blocks_forbidden_capabilities_and_autonomy_change(client: AsyncClient) -> None:
    boot = await client.post(
        "/api/v1/auth/bootstrap",
        json={"email": "owner@riaan.local", "display_name": "Owner", "password": "OwnerPassword!2026"},
    )
    headers = {"Authorization": f"Bearer {boot.json()['data']['access_token']}"}

    bad_cap = await client.post(
        "/api/v1/connections",
        headers=headers,
        json={"broker_code": "groww", "label": "illegal", "capabilities": ["place_order"]},
    )
    assert bad_cap.status_code == 403
    assert bad_cap.json()["error"]["code"] == "READ_ONLY_POLICY_VIOLATION"

    bad_mode = await client.put(
        "/api/v1/system/config",
        headers=headers,
        json={"key": "autonomy_mode", "value": "autonomous_trading", "is_secret": False},
    )
    assert bad_mode.status_code == 403
    assert bad_mode.json()["error"]["code"] == "READ_ONLY_POLICY_VIOLATION"

    # Simulated order routes must never exist.
    for path in ["/api/v1/orders", "/api/v1/trade/buy", "/api/v1/mf/redeem", "/api/v1/sip/create"]:
        assert (await client.post(path, headers=headers)).status_code == 404
