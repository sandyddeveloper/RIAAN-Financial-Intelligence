"""Unit tests for standardised response envelopes, security headers, Host guard, and rate limiting."""

from __future__ import annotations

import pytest
from app.core.exceptions import RiaanError
from app.main import create_app
from httpx import ASGITransport, AsyncClient
from tests.conftest import make_test_settings

pytestmark = pytest.mark.unit


async def test_health_response_envelope_and_security_headers() -> None:
    app = create_app(make_test_settings())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
        resp = await ac.get("/api/v1/health", headers={"X-Request-ID": "req-abc-123"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["data"]["autonomy_mode"] == "recommendation_only"
    assert body["meta"]["read_only"] is True
    assert body["meta"]["request_id"] == "req-abc-123"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["x-riaan-mode"] == "recommendation-only"


async def test_dns_rebinding_host_header_rejected() -> None:
    app = create_app(make_test_settings())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://evil.attacker.com") as ac:
        resp = await ac.get("/api/v1/health")
    assert resp.status_code == 400
    assert resp.json()["success"] is False
    assert resp.json()["error"]["code"] == "INVALID_HOST"


async def test_unhandled_exception_does_not_leak_traceback() -> None:
    app = create_app(make_test_settings())

    @app.get("/api/v1/_boom_test")
    async def _boom():
        raise RuntimeError("secret_internal_db_password=DoNotLeak")

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as ac:
        resp = await ac.get("/api/v1/_boom_test")
    assert resp.status_code == 500
    body = resp.json()
    assert body["success"] is False
    assert body["error"]["code"] == "INTERNAL_ERROR"
    assert "DoNotLeak" not in resp.text
    assert "Traceback" not in resp.text


async def test_domain_error_sanitizes_secrets_in_message() -> None:
    app = create_app(make_test_settings())

    @app.get("/api/v1/_err_test")
    async def _err():
        raise RiaanError("Failed for PAN=ABCDE1234F", status_code=400)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
        resp = await ac.get("/api/v1/_err_test")
    assert resp.status_code == 400
    assert "ABCDE1234F" not in resp.text
    assert "[REDACTED_PAN]" in resp.text


async def test_rate_limit_middleware_returns_429() -> None:
    app = create_app(make_test_settings(rate_limit_enabled=True, api_rate_limit_per_minute=2))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
        r1 = await ac.get("/api/v1/does-not-exist")
        r2 = await ac.get("/api/v1/does-not-exist")
        r3 = await ac.get("/api/v1/does-not-exist")
    assert r1.status_code == 404
    assert r2.status_code == 404
    assert r3.status_code == 429
    assert r3.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"


@pytest.mark.parametrize(
    "auth_path",
    [
        "/api/v1/auth/bootstrap",
        "/api/v1/auth/login",
        "/api/v1/auth/refresh",
        "/api/v1/auth/logout",
        "/api/v1/auth/native/bootstrap",
        "/api/v1/auth/native/login",
        "/api/v1/auth/native/refresh",
        "/api/v1/auth/native/logout",
    ],
)
async def test_all_auth_routes_use_stricter_auth_rate_limit_bucket(auth_path: str) -> None:
    from app.db.session import get_db_session

    app = create_app(
        make_test_settings(
            rate_limit_enabled=True,
            auth_rate_limit_per_minute=2,
            api_rate_limit_per_minute=100,
        )
    )

    async def _stub_db():
        yield None

    app.dependency_overrides[get_db_session] = _stub_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
        r1 = await ac.post(auth_path, json={})
        r2 = await ac.post(auth_path, json={})
        r3 = await ac.post(auth_path, json={})
    assert r1.status_code != 429
    assert r2.status_code != 429
    assert r3.status_code == 429
    assert r3.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"


async def test_auth_refresh_commits_before_response_is_sent() -> None:
    """Verify Depends(get_db_session, scope='function') commits before FastAPI emits the HTTP response."""
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock, patch
    from uuid import uuid4

    from app.db.models.user import User
    from app.db.session import get_db_session
    from app.services.auth_service import TokenPair

    events: list[str] = []
    app = create_app(make_test_settings())

    async def _tracked_db():
        events.append("db_enter")
        try:
            yield AsyncMock()
            events.append("db_commit")
        except Exception:
            events.append("db_rollback")
            raise

    app.dependency_overrides[get_db_session] = _tracked_db

    now = datetime.now(timezone.utc)
    fake_user = User(
        id=uuid4(),
        email="u@riaan.local",
        display_name="Owner",
        password_hash="$argon2id$stub",
        role="owner",
        is_active=True,
        last_login_at=now,
    )
    fake_pair = TokenPair(
        access_token="access-token-stub",
        access_expires_at=now + timedelta(minutes=15),
        refresh_token="r" * 48,
        refresh_expires_at=now + timedelta(days=7),
        session_id=uuid4(),
        user=fake_user,
    )

    # Record http.response.start directly at ASGI boundary.
    async def _recording_app(scope, receive, send):
        async def _send(message):
            if message.get("type") == "http.response.start":
                events.append("response_start")
            await send(message)

        await app(scope, receive, _send)

    with patch("app.services.auth_service.refresh_session", new=AsyncMock(return_value=fake_pair)):
        async with AsyncClient(transport=ASGITransport(app=_recording_app), base_url="http://testserver") as ac:
            resp = await ac.post("/api/v1/auth/native/refresh", json={"refresh_token": "x" * 32})

    assert resp.status_code == 200
    assert events == ["db_enter", "db_commit", "response_start"]
