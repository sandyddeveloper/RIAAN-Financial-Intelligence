"""Unit tests for Phase A2.2 Provider Adapter Framework (DTOs, Keyring, SSRF HTTP client)."""

from __future__ import annotations

import socket
from datetime import date, datetime, timezone
from decimal import Decimal, localcontext
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.accounting.services.market_data_providers import (
    KeyringSecretCipher,
    NormalizedFxQuote,
    NormalizedPriceQuote,
    ProviderAuthError,
    ProviderCredentialDecryptionError,
    ProviderDataValidationError,
    ProviderRateLimitError,
    ProviderResourceNotFoundError,
    ProviderSsrfBlockedError,
    ProviderTransientError,
    SecureProviderHttpClient,
    validate_provider_capabilities,
)
from cryptography.fernet import Fernet

pytestmark = pytest.mark.unit


def test_normalized_quote_validation_and_canonical_sha256() -> None:
    inst_id, prov_id = uuid4(), uuid4()
    ts = datetime(2025, 3, 1, 10, 0, tzinfo=timezone.utc)
    fetched = datetime(2025, 3, 1, 10, 5, tzinfo=timezone.utc)

    q1 = NormalizedPriceQuote(
        instrument_id=inst_id,
        provider_id=prov_id,
        price_date=date(2025, 3, 1),
        price_timestamp=ts,
        interval="1D",
        price_type="EOD_CLOSE",
        is_adjusted=False,
        open_price=Decimal("100.5000"),
        high_price=Decimal("105.00"),
        low_price=Decimal("99.0"),
        close_price=Decimal("102.25"),
        volume=Decimal("1000"),
        currency="INR",
        fetched_at=fetched,
    )
    q2 = NormalizedPriceQuote(
        instrument_id=inst_id,
        provider_id=prov_id,
        price_date=date(2025, 3, 1),
        price_timestamp=ts,
        interval="1D",
        price_type="EOD_CLOSE",
        is_adjusted=False,
        open_price=Decimal("100.5"),
        high_price=Decimal("105"),
        low_price=Decimal("99.00"),
        close_price=Decimal("102.250"),
        volume=Decimal("1000.00"),
        currency="INR",
        fetched_at=fetched,
    )
    assert q1.canonical_sha256() == q2.canonical_sha256()

    # Canonical digest is independent of active decimal context precision (e.g., prec=2)
    q_diff = NormalizedPriceQuote(
        instrument_id=inst_id,
        provider_id=prov_id,
        price_date=date(2025, 3, 1),
        price_timestamp=ts,
        interval="1D",
        price_type="EOD_CLOSE",
        is_adjusted=False,
        close_price=Decimal("102.26"),
        currency="INR",
        fetched_at=fetched,
    )
    with localcontext() as ctx:
        ctx.prec = 2
        assert q1.canonical_sha256() != q_diff.canonical_sha256()

    # Reject float
    with pytest.raises(ProviderDataValidationError):
        NormalizedPriceQuote(
            instrument_id=inst_id,
            provider_id=prov_id,
            price_date=date(2025, 3, 1),
            price_timestamp=ts,
            interval="1D",
            price_type="EOD_CLOSE",
            is_adjusted=False,
            close_price=102.25,  # type: ignore[arg-type]
            currency="INR",
            fetched_at=fetched,
        )

    # Reject high < low independently
    with pytest.raises(ProviderDataValidationError):
        NormalizedPriceQuote(
            instrument_id=inst_id,
            provider_id=prov_id,
            price_date=date(2025, 3, 1),
            price_timestamp=ts,
            interval="1D",
            price_type="EOD_CLOSE",
            is_adjusted=False,
            high_price=Decimal("95"),
            low_price=Decimal("99"),
            close_price=Decimal("97"),
            currency="INR",
            fetched_at=fetched,
        )

    # Reject open outside [low, high]
    with pytest.raises(ProviderDataValidationError):
        NormalizedPriceQuote(
            instrument_id=inst_id,
            provider_id=prov_id,
            price_date=date(2025, 3, 1),
            price_timestamp=ts,
            interval="1D",
            price_type="EOD_CLOSE",
            is_adjusted=False,
            open_price=Decimal("90"),
            low_price=Decimal("95"),
            high_price=Decimal("105"),
            close_price=Decimal("100"),
            currency="INR",
            fetched_at=fetched,
        )

    # FX quote validation
    fx = NormalizedFxQuote(
        base_currency="USD",
        quote_currency="INR",
        rate=Decimal("83.50"),
        rate_date=date(2025, 3, 1),
        rate_timestamp=ts,
        rate_type="RBI_REF",
        provider_id=prov_id,
        fetched_at=fetched,
    )
    assert fx.rate == Decimal("83.50")

    with pytest.raises(ProviderDataValidationError):
        validate_provider_capabilities({"unknown": True})


def test_keyring_secret_cipher_rotation_and_failure() -> None:
    k1 = Fernet.generate_key().decode("utf-8")
    k2 = Fernet.generate_key().decode("utf-8")
    ring_v1 = KeyringSecretCipher({1: k1}, primary_version=1)
    ct1, ver1 = ring_v1.encrypt("super-secret-api-key")
    assert ver1 == 1

    # Rotate to primary_version=2 while retaining key 1
    ring_v2 = KeyringSecretCipher({1: k1, 2: k2}, primary_version=2)
    assert ring_v2.decrypt(ct1, key_version=1) == "super-secret-api-key"

    ct2, ver2 = ring_v2.encrypt("new-secret")
    assert ver2 == 2
    assert ring_v2.decrypt(ct2, key_version=2) == "new-secret"

    with pytest.raises(ProviderCredentialDecryptionError):
        ring_v2.decrypt(ct2, key_version=99)

    with pytest.raises(ProviderCredentialDecryptionError):
        ring_v2.decrypt(ct2, key_version=1)


async def test_secure_http_client_ssrf_pinning_redirects_and_redaction() -> None:
    captured: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "https://169.254.169.254/latest"})
        if request.url.path == "/auth-fail":
            return httpx.Response(401)
        if request.url.path == "/rate-limit":
            return httpx.Response(429, headers={"Retry-After": "2"})
        if request.url.path == "/not-found":
            return httpx.Response(404)
        if request.url.path == "/bad-request":
            return httpx.Response(400)
        if request.url.path == "/timeout-408":
            return httpx.Response(408)
        if request.url.path == "/server-err":
            return httpx.Response(503)
        return httpx.Response(200, json={"ok": True})

    def _public_dns(host: str, port: int, **_: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    client = SecureProviderHttpClient(
        allowed_hosts=frozenset({"api.example.com"}),
        transport=httpx.MockTransport(_handler),
        dns_resolver=_public_dns,
    )

    data = await client.get_json("https://api.example.com/quotes?api_key=SECRET123")
    assert data == {"ok": True}
    assert captured[-1].url.host == "93.184.216.34"
    assert captured[-1].headers["Host"] == "api.example.com"
    assert captured[-1].extensions["sni_hostname"] == "api.example.com"

    # Non-HTTPS, unallowlisted host, embedded credentials blocked
    with pytest.raises(ProviderSsrfBlockedError):
        await client.get_json("http://api.example.com/quotes")
    with pytest.raises(ProviderSsrfBlockedError):
        await client.get_json("https://evil.example.net/quotes")
    with pytest.raises(ProviderSsrfBlockedError):
        await client.get_json("https://user:pass@api.example.com/quotes")

    # Redirect blocked
    with pytest.raises(ProviderSsrfBlockedError):
        await client.get_json("https://api.example.com/redirect")

    # 401/429/503 mapped and URL secrets redacted
    with pytest.raises(ProviderAuthError) as exc_401:
        await client.get_json("https://api.example.com/auth-fail?api_key=TOPSECRET")
    assert "TOPSECRET" not in str(exc_401.value)
    assert "[REDACTED]" in str(exc_401.value)

    with pytest.raises(ProviderRateLimitError) as exc_429:
        await client.get_json("https://api.example.com/rate-limit")
    assert exc_429.value.retry_after_seconds == 2.0

    with pytest.raises(ProviderResourceNotFoundError) as exc_404:
        await client.get_json("https://api.example.com/not-found")
    assert exc_404.value.is_transient is False
    assert exc_404.value.trips_circuit is False

    with pytest.raises(ProviderDataValidationError) as exc_400:
        await client.get_json("https://api.example.com/bad-request")
    assert exc_400.value.is_transient is False
    assert exc_400.value.trips_circuit is False

    with pytest.raises(ProviderTransientError) as exc_408:
        await client.get_json("https://api.example.com/timeout-408")
    assert exc_408.value.is_transient is True
    assert exc_408.value.trips_circuit is True

    with pytest.raises(ProviderTransientError):
        await client.get_json("https://api.example.com/server-err")

    # Private / loopback / metadata IPv4 & IPv6 DNS results blocked
    for bad_ip in ["127.0.0.1", "10.0.0.5", "169.254.169.254", "::1", "fe80::1", "fc00::1"]:
        bad_client = SecureProviderHttpClient(
            allowed_hosts=frozenset({"api.example.com"}),
            transport=httpx.MockTransport(_handler),
            dns_resolver=lambda h, p, _ip=bad_ip, **_: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (_ip, p))
            ],
        )
        with pytest.raises(ProviderSsrfBlockedError):
            await bad_client.get_json("https://api.example.com/quotes")
