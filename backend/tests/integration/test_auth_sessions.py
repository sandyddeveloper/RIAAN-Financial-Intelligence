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
    assert "refresh_token" not in data
    assert "riaan_refresh_token=" in r1.headers.get("set-cookie", "").lower()

    r2 = await client.post("/api/v1/auth/bootstrap", json=_OWNER)
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "CONFLICT"


async def test_cookie_login_refresh_rotation_and_logout_never_expose_refresh_token(client: AsyncClient) -> None:
    boot = await client.post("/api/v1/auth/bootstrap", json=_OWNER)
    assert boot.status_code == 201
    assert "refresh_token" not in boot.json()["data"]

    bad = await client.post("/api/v1/auth/login", json={"email": _OWNER["email"], "password": "wrong-password"})
    assert bad.status_code == 401

    login = await client.post(
        "/api/v1/auth/login",
        json={"email": _OWNER["email"], "password": _OWNER["password"], "client_label": "cookie-client"},
    )
    assert login.status_code == 200
    tok = login.json()["data"]
    assert "refresh_token" not in tok
    access_token = tok["access_token"]
    cookie_1 = login.cookies.get("riaan_refresh_token")
    assert cookie_1
    headers = {"Authorization": f"Bearer {access_token}"}

    me = await client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["data"]["email"] == _OWNER["email"]

    # Sending refresh_token only in JSON body (without cookie) must fail on cookie route.
    client.cookies.clear()
    no_cookie = await client.post("/api/v1/auth/refresh", json={"refresh_token": cookie_1})
    assert no_cookie.status_code == 401

    # Rotate strictly via HttpOnly cookie.
    client.cookies.set("riaan_refresh_token", cookie_1)
    ref = await client.post("/api/v1/auth/refresh")
    assert ref.status_code == 200
    assert "refresh_token" not in ref.json()["data"]
    cookie_2 = ref.cookies.get("riaan_refresh_token")
    assert cookie_2 and cookie_2 != cookie_1

    # Old cookie replay must fail!
    client.cookies.clear()
    client.cookies.set("riaan_refresh_token", cookie_1)
    replay = await client.post("/api/v1/auth/refresh")
    assert replay.status_code == 401

    # Sessions listing works.
    sess_resp = await client.get("/api/v1/auth/sessions", headers=headers)
    assert sess_resp.status_code == 200
    assert len(sess_resp.json()["data"]) == 2

    # Logout revokes current session and immediately invalidates access & cookie refresh tokens.
    out = await client.post("/api/v1/auth/logout", headers=headers)
    assert out.status_code == 200

    after = await client.get("/api/v1/auth/me", headers=headers)
    assert after.status_code == 401

    client.cookies.clear()
    client.cookies.set("riaan_refresh_token", cookie_2)
    ref_after = await client.post("/api/v1/auth/refresh")
    assert ref_after.status_code == 401


async def test_native_client_auth_rotation_and_no_cookies(client: AsyncClient) -> None:
    """Native desktop/mobile flow returns JSON refresh tokens, sets ZERO cookies, and rotates atomically."""
    import asyncio

    boot = await client.post("/api/v1/auth/native/bootstrap", json=_OWNER)
    assert boot.status_code == 201
    assert "set-cookie" not in boot.headers
    boot_data = boot.json()["data"]
    assert boot_data["refresh_token"]
    assert boot_data["refresh_expires_at"]
    assert boot_data["token_storage_requirement"] == "os_secure_storage"

    login = await client.post(
        "/api/v1/auth/native/login",
        json={"email": _OWNER["email"], "password": _OWNER["password"], "client_label": "desktop-app"},
    )
    assert login.status_code == 200
    assert "set-cookie" not in login.headers
    tok = login.json()["data"]
    refresh_1 = tok["refresh_token"]
    access_token = tok["access_token"]
    headers = {"Authorization": f"Bearer {access_token}"}

    # Rotate once via JSON body.
    ref = await client.post("/api/v1/auth/native/refresh", json={"refresh_token": refresh_1})
    assert ref.status_code == 200
    assert "set-cookie" not in ref.headers
    refresh_2 = ref.json()["data"]["refresh_token"]
    assert refresh_2 != refresh_1

    # Old refresh token replay fails closed.
    replay = await client.post("/api/v1/auth/native/refresh", json={"refresh_token": refresh_1})
    assert replay.status_code == 401

    # Concurrent rotation race using refresh_2: strictly 1 wins, 3 fail with 401.
    race_resps = await asyncio.gather(
        *[client.post("/api/v1/auth/native/refresh", json={"refresh_token": refresh_2}) for _ in range(4)]
    )
    statuses = [r.status_code for r in race_resps]
    assert statuses.count(200) == 1
    assert statuses.count(401) == 3
    winner_refresh = next(r.json()["data"]["refresh_token"] for r in race_resps if r.status_code == 200)

    # Native route ignores cookies even when present.
    client.cookies.set("riaan_refresh_token", winner_refresh)
    missing_body = await client.post("/api/v1/auth/native/refresh", json={})
    assert missing_body.status_code == 422

    # Native logout revokes session without setting cookies.
    out = await client.post("/api/v1/auth/native/logout", headers=headers)
    assert out.status_code == 200
    assert "set-cookie" not in out.headers

    assert (await client.get("/api/v1/auth/me", headers=headers)).status_code == 401
    assert (
        await client.post("/api/v1/auth/native/refresh", json={"refresh_token": winner_refresh})
    ).status_code == 401


async def test_concurrent_bootstrap_allows_only_one_owner(db_engine) -> None:
    """Multiple simultaneous bootstrap calls must serialize on the DB advisory lock."""
    import asyncio

    from app.core.exceptions import ConflictError
    from app.services import auth_service
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from tests.conftest import make_test_settings

    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE audit_events, auth_sessions, broker_connections, "
                "user_settings, users RESTART IDENTITY CASCADE"
            )
        )

    settings = make_test_settings()
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async def _attempt(idx: int) -> str:
        async with factory() as session:
            try:
                await auth_service.bootstrap_owner(
                    session,
                    settings,
                    email=f"race-{idx}@riaan.local",
                    display_name=f"Owner {idx}",
                    password="UltraStrongPassword#2026",
                )
                await session.commit()
                return "created"
            except ConflictError:
                await session.rollback()
                return "conflict"

    results = await asyncio.gather(*[_attempt(i) for i in range(6)])
    assert results.count("created") == 1
    assert results.count("conflict") == 5

    async with db_engine.connect() as conn:
        count = (await conn.execute(text("SELECT count(*) FROM users"))).scalar_one()
        assert count == 1


async def test_production_auth_cookies_enforce_secure_httponly_samesite(db_engine) -> None:
    """Verify cookie flow enforces Secure, HttpOnly, SameSite=strict and never exposes refresh_token in JSON."""
    from app.db.session import get_db_session
    from app.main import create_app
    from httpx import ASGITransport
    from httpx import AsyncClient as HttpxAsyncClient
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from tests.conftest import make_test_settings

    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE audit_events, auth_sessions, broker_connections, "
                "user_settings, users RESTART IDENTITY CASCADE"
            )
        )

    prod_settings = make_test_settings(
        env="production",
        jwt_secret_key="prod-jwt-key-" + "z" * 40,
        database_url="postgresql+asyncpg://riaan_app:StrongUniqueDbPwd99!@127.0.0.1:5432/riaan_wealth",
        cookie_secure=True,
        cookie_samesite="strict",
        allowed_hosts="localhost,127.0.0.1",
        cors_origins="",
        rate_limit_enabled=True,
        db_echo=False,
        log_level="INFO",
    )
    app = create_app(prod_settings)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async def _override_db():
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db_session] = _override_db

    def _assert_cookie_hardened(resp) -> None:
        raw_cookie = resp.headers.get("set-cookie", "")
        lower = raw_cookie.lower()
        assert "riaan_refresh_token=" in lower
        assert "httponly" in lower
        assert "secure" in lower
        assert "samesite=strict" in lower

    async with HttpxAsyncClient(transport=ASGITransport(app=app), base_url="https://localhost") as ac:
        boot = await ac.post("/api/v1/auth/bootstrap", json=_OWNER)
        assert boot.status_code == 201
        assert "refresh_token" not in boot.json()["data"]
        _assert_cookie_hardened(boot)

        login = await ac.post(
            "/api/v1/auth/login",
            json={"email": _OWNER["email"], "password": _OWNER["password"]},
        )
        assert login.status_code == 200
        assert "refresh_token" not in login.json()["data"]
        _assert_cookie_hardened(login)
        tok = login.json()["data"]

        ref = await ac.post("/api/v1/auth/refresh")
        assert ref.status_code == 200
        assert "refresh_token" not in ref.json()["data"]
        _assert_cookie_hardened(ref)

        logout = await ac.post(
            "/api/v1/auth/logout",
            headers={"Authorization": f"Bearer {tok['access_token']}"},
        )
        assert logout.status_code == 200
        _assert_cookie_hardened(logout)

