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
