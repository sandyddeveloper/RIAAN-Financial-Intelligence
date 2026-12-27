"""Integration tests for settings, encrypted broker metadata, providers, and system config."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.integration


async def test_foundation_crud_and_secret_encryption(client: AsyncClient, db_engine: AsyncEngine) -> None:
    boot = await client.post(
        "/api/v1/auth/bootstrap",
        json={"email": "owner@riaan.local", "display_name": "Owner", "password": "OwnerPassword!2026"},
    )
    headers = {"Authorization": f"Bearer {boot.json()['data']['access_token']}"}

    # 1. User Settings
    s_get = await client.get("/api/v1/settings", headers=headers)
    assert s_get.status_code == 200
    assert s_get.json()["data"]["base_currency"] == "INR"

    s_put = await client.put(
        "/api/v1/settings",
        headers=headers,
        json={"risk_profile": "growth", "preferred_local_model": "qwen2.5:7b"},
    )
    assert s_put.status_code == 200
    assert s_put.json()["data"]["risk_profile"] == "growth"

    # 2. Broker Connection (read-only metadata; secret_ref encrypted in DB, never returned)
    raw_ref = "keyring://riaan/groww-readonly-slot-42"
    c_post = await client.post(
        "/api/v1/connections",
        headers=headers,
        json={
            "broker_code": "groww",
            "label": "Primary Groww",
            "capabilities": ["holdings.read", "csv.import_manual"],
            "secret_ref": raw_ref,
        },
    )
    assert c_post.status_code == 201
    c_data = c_post.json()["data"]
    assert c_data["access_mode"] == "read_only"
    assert c_data["has_secret_ref"] is True
    assert raw_ref not in c_post.text

    async with db_engine.connect() as conn:
        db_val = (await conn.execute(text("SELECT secret_ref_encrypted FROM broker_connections"))).scalar_one()
        assert db_val is not None
        assert db_val != raw_ref
        assert raw_ref not in db_val

    c_del = await client.delete(f"/api/v1/connections/{c_data['id']}", headers=headers)
    assert c_del.status_code == 200

    # 3. Data Providers
    p_list = await client.get("/api/v1/providers", headers=headers)
    assert p_list.status_code == 200
    assert len(p_list.json()["data"]) == 12

    p_toggle = await client.patch("/api/v1/providers/yfinance", headers=headers, json={"is_enabled": False})
    assert p_toggle.status_code == 200
    assert p_toggle.json()["data"]["is_enabled"] is False

    # 4. System Config (secret encrypted in DB & masked in API)
    secret_val = "fred-super-secret-api-key-999"
    sc_put = await client.put(
        "/api/v1/system/config",
        headers=headers,
        json={"key": "fred_api_key", "value": secret_val, "is_secret": True},
    )
    assert sc_put.status_code == 200
    assert sc_put.json()["data"]["value"] == "[REDACTED]"
    assert secret_val not in sc_put.text

    async with db_engine.connect() as conn:
        stored = (
            await conn.execute(text("SELECT value_text FROM system_config WHERE key = 'fred_api_key'"))
        ).scalar_one()
        assert stored != secret_val
        assert secret_val not in stored

    sc_list = await client.get("/api/v1/system/config", headers=headers)
    assert sc_list.status_code == 200
    assert secret_val not in sc_list.text

    info = await client.get("/api/v1/system/info", headers=headers)
    assert info.status_code == 200
    assert info.json()["data"]["redis_enabled"] is False
    assert info.json()["data"]["ai_engine_loaded"] is False
