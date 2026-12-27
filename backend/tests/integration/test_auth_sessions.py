"""Integration tests for owner bootstrap, login, token rotation, sessions, and logout."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.integration

_OWNER = {
    "email": "owner@riaan.local",
    "display_name": "RIAAN Owner",
    "password": "UltraStrongPassword#2026",
    "client_label": "pytest-web",
}


async def test_bootstrap_only_allowed_once(client: AsyncClient) -> None:
    r1 = await client.post("/api/v1/auth/bootstrap", json=_OWNER)
    assert r1.status_code == 201
    data = r1.json()["data"]
    assert data["user"]["role"] == "owner"
    assert data["access_token"]
    assert data["refresh_token"]

    r2 = await client.post("/api/v1/auth/bootstrap", json=_OWNER)
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "CONFLICT"


async def test_login_refresh_rotation_and_logout_flow(client: AsyncClient) -> None:
    boot = await client.post("/api/v1/auth/bootstrap", json=_OWNER)
    assert boot.status_code == 201

    bad = await client.post("/api/v1/auth/login", json={"email": _OWNER["email"], "password": "wrong-password"})
    assert bad.status_code == 401

    login = await client.post(
        "/api/v1/auth/login",
        json={"email": _OWNER["email"], "password": _OWNER["password"], "client_label": "mobile-test"},
    )
    assert login.status_code == 200
    tok = login.json()["data"]
    access_token = tok["access_token"]
    refresh_1 = tok["refresh_token"]
    headers = {"Authorization": f"Bearer {access_token}"}

    me = await client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["data"]["email"] == _OWNER["email"]

    # Rotate refresh token once.
    ref = await client.post("/api/v1/auth/refresh", json={"refresh_token": refresh_1})
    assert ref.status_code == 200
    refresh_2 = ref.json()["data"]["refresh_token"]
    assert refresh_2 != refresh_1

    # Old refresh token replay must fail!
    replay = await client.post("/api/v1/auth/refresh", json={"refresh_token": refresh_1})
    assert replay.status_code == 401

    # Sessions listing works.
    sess_resp = await client.get("/api/v1/auth/sessions", headers=headers)
    assert sess_resp.status_code == 200
    assert len(sess_resp.json()["data"]) == 2

    # Logout revokes current session and immediately invalidates its access token.
    out = await client.post("/api/v1/auth/logout", headers=headers)
    assert out.status_code == 200

    after = await client.get("/api/v1/auth/me", headers=headers)
    assert after.status_code == 401

    ref_after = await client.post("/api/v1/auth/refresh", json={"refresh_token": refresh_2})
    assert ref_after.status_code == 401
