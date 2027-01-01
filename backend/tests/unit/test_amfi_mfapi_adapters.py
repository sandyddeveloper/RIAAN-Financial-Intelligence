"""Unit tests for Phase A3.1 AMFI NAVAll.txt and MFAPI adapters."""

from __future__ import annotations

import asyncio
import socket
import ssl
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.accounting.services.market_data_providers import (
    AmfiNavAdapter,
    MfapiNavAdapter,
    ProviderDataValidationError,
    ProviderSymbolNotFoundError,
    ProviderTransientError,
    SecureProviderHttpClient,
)
from app.accounting.services.market_data_providers.amfi import indian_market_close_utc
from app.accounting.services.market_data_providers.mfapi import parse_mfapi_scheme_payload

pytestmark = pytest.mark.unit

_SAMPLE_NAVALL = """Scheme Code;ISIN Div Payout/ISIN Growth;ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date
Open Ended Schemes(Equity Scheme - Large Cap Fund)
001234;INF109K01Z48;INF109K01Z55;Sample Leading Zero Fund - Growth;125.4567;01-Apr-2025
118989;INF209K01157;-;Sample Growth Fund;88.1200;01-Apr-2025
118990;INF999K01001;-;Dup ISIN Fund A;50.0000;01-Apr-2025
118991;INF999K01001;-;Dup ISIN Fund B;60.0000;01-Apr-2025
118992;INF888K01002;-;NA NAV Fund;N.A.;01-Apr-2025
118993;INF777K01003;-;Old Date Fund;42.1000;25-Mar-2025
"""


def _public_dns(host: str, port: int, **_: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def test_indian_market_close_utc_conversion() -> None:
    nav_dt = date(2025, 4, 1)
    ts = indian_market_close_utc(nav_dt)
    assert ts == datetime(2025, 4, 1, 10, 0, tzinfo=timezone.utc)
    assert ts.date() == nav_dt


async def test_amfi_adapter_parsing_leading_zeros_isin_columns_and_errors() -> None:
    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_SAMPLE_NAVALL)

    http = SecureProviderHttpClient(
        allowed_hosts=frozenset({"www.amfiindia.com"}),
        transport=httpx.MockTransport(_handler),
        dns_resolver=_public_dns,
    )
    adapter = AmfiNavAdapter(http_client=http)
    prov_id = uuid4()
    i_code, i_isin1, i_isin2, i_dup, i_na, i_missing, i_oob = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )

    batch = await adapter.fetch_prices_batch(
        provider_id=prov_id,
        symbols={
            i_code: "001234",  # leading-zero scheme code
            i_isin1: "INF209K01157",  # primary ISIN column
            i_isin2: "INF109K01Z55",  # reinvestment ISIN column
            i_dup: "INF999K01001",  # ambiguous ISIN across 2 schemes
            i_na: "118992",  # N.A. NAV
            i_missing: "999999",  # missing scheme
            i_oob: "118993",  # valid scheme, date outside [from_date, to_date]
        },
        from_date=date(2025, 4, 1),
        to_date=date(2025, 4, 1),
        fail_fast=False,
    )

    by_inst = {q.instrument_id: q for q in batch.quotes}
    assert set(by_inst.keys()) == {i_code, i_isin1, i_isin2}
    assert by_inst[i_code].close_price == Decimal("125.4567")
    assert by_inst[i_code].interval == "NAV"
    assert by_inst[i_code].price_type == "NAV"
    assert by_inst[i_code].currency == "INR"
    assert by_inst[i_code].price_timestamp == datetime(2025, 4, 1, 10, 0, tzinfo=timezone.utc)
    assert by_inst[i_isin1].close_price == Decimal("88.1200")
    assert by_inst[i_isin2].close_price == Decimal("125.4567")

    err_by_inst = {e.instrument_id: e.failure_category for e in batch.item_errors}
    assert err_by_inst == {
        i_dup: "AMBIGUOUS_IDENTIFIER",
        i_na: "INVALID_PROVIDER_PAYLOAD",
        i_missing: "SYMBOL_NOT_FOUND",
    }


def test_mfapi_payload_parsing_duplicate_collapse_and_conflict() -> None:
    inst_id, prov_id = uuid4(), uuid4()
    fetched = datetime(2025, 4, 2, 12, 0, tzinfo=timezone.utc)

    # Identical duplicate date collapses cleanly
    ok_payload = {
        "meta": {"scheme_code": "001234"},
        "status": "SUCCESS",
        "data": [
            {"date": "01-04-2025", "nav": "100.2500"},
            {"date": "01-04-2025", "nav": "100.25"},
            {"date": "02-04-2025", "nav": "101.0000"},
            {"date": "25-03-2025", "nav": "98.0000"},
        ],
    }
    quotes = parse_mfapi_scheme_payload(
        payload=ok_payload,
        instrument_id=inst_id,
        provider_id=prov_id,
        from_date=date(2025, 4, 1),
        to_date=date(2025, 4, 2),
        fetched_at=fetched,
    )
    assert len(quotes) == 2
    assert quotes[0].price_date == date(2025, 4, 1)
    assert quotes[0].close_price == Decimal("100.2500")
    assert quotes[1].price_date == date(2025, 4, 2)

    # Conflicting duplicate date raises ProviderDataValidationError
    conflict_payload = {
        "meta": {"scheme_code": "001234"},
        "status": "SUCCESS",
        "data": [
            {"date": "01-04-2025", "nav": "100.25"},
            {"date": "01-04-2025", "nav": "100.99"},
        ],
    }
    with pytest.raises(ProviderDataValidationError):
        parse_mfapi_scheme_payload(
            payload=conflict_payload,
            instrument_id=inst_id,
            provider_id=prov_id,
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 2),
            fetched_at=fetched,
        )

    # Valid scheme metadata with empty data list returns [] (zero observations, not missing scheme)
    empty_res = parse_mfapi_scheme_payload(
        payload={"meta": {"scheme_code": "001234"}, "status": "SUCCESS", "data": []},
        instrument_id=inst_id,
        provider_id=prov_id,
        from_date=date(2025, 4, 1),
        to_date=date(2025, 4, 2),
        fetched_at=fetched,
    )
    assert empty_res == []

    # Missing/empty metadata still raises ProviderSymbolNotFoundError
    with pytest.raises(ProviderSymbolNotFoundError):
        parse_mfapi_scheme_payload(
            payload={"meta": {}, "status": "SUCCESS", "data": []},
            instrument_id=inst_id,
            provider_id=prov_id,
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 2),
            fetched_at=fetched,
        )


class _DummyResilience:
    async def execute_with_retry(self, *, provider_id, operation):  # type: ignore[no-untyped-def]
        return await operation()


async def test_http_client_classifies_tls_errors_and_mfapi_treats_dns_tls_fatal() -> None:
    def _tls_handler(_request: httpx.Request) -> httpx.Response:
        try:
            raise ssl.SSLError("CERTIFICATE_VERIFY_FAILED")
        except ssl.SSLError as ssl_exc:
            raise httpx.ConnectError("TLS handshake failed") from ssl_exc

    tls_client = SecureProviderHttpClient(
        allowed_hosts=frozenset({"api.mfapi.in"}),
        transport=httpx.MockTransport(_tls_handler),
        dns_resolver=_public_dns,
    )
    with pytest.raises(ProviderTransientError) as exc_tls:
        await tls_client.get_json("https://api.mfapi.in/mf/118989")
    assert exc_tls.value.failure_category == "TLS_HANDSHAKE_FAILED"

    mfapi_tls = MfapiNavAdapter(resilience=_DummyResilience(), http_client=tls_client)  # type: ignore[arg-type]
    with pytest.raises(ProviderTransientError) as exc_batch_tls:
        await mfapi_tls.fetch_prices_batch(
            provider_id=uuid4(),
            symbols={uuid4(): "118989", uuid4(): "118990"},
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 2),
            fail_fast=False,
        )
    assert exc_batch_tls.value.failure_category == "TLS_HANDSHAKE_FAILED"

    dns_client = SecureProviderHttpClient(
        allowed_hosts=frozenset({"api.mfapi.in"}),
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
        dns_resolver=lambda _h, _p, **_: (_ for _ in ()).throw(socket.gaierror("DNS fail")),
    )
    mfapi_dns = MfapiNavAdapter(resilience=_DummyResilience(), http_client=dns_client)  # type: ignore[arg-type]
    with pytest.raises(ProviderTransientError) as exc_batch_dns:
        await mfapi_dns.fetch_prices_batch(
            provider_id=uuid4(),
            symbols={uuid4(): "118989", uuid4(): "118990"},
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 2),
            fail_fast=False,
        )
    assert exc_batch_dns.value.failure_category == "DNS_RESOLUTION_FAILED"

    # Isolated HTTP 5xx and scheme timeout still downgrade to ProviderItemError when fail_fast=False
    def _mixed_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/118989"):
            return httpx.Response(503)
        if request.url.path.endswith("/118990"):
            raise httpx.ReadTimeout("per-scheme timeout")
        return httpx.Response(
            200,
            json={
                "meta": {"scheme_code": "118991"},
                "status": "SUCCESS",
                "data": [{"date": "01-04-2025", "nav": "10.00"}],
            },
        )

    mixed_client = SecureProviderHttpClient(
        allowed_hosts=frozenset({"api.mfapi.in"}),
        transport=httpx.MockTransport(_mixed_handler),
        dns_resolver=_public_dns,
    )
    mfapi_mixed = MfapiNavAdapter(resilience=_DummyResilience(), http_client=mixed_client)  # type: ignore[arg-type]
    batch_res = await mfapi_mixed.fetch_prices_batch(
        provider_id=uuid4(),
        symbols={uuid4(): "118989", uuid4(): "118990", uuid4(): "118991"},
        from_date=date(2025, 4, 1),
        to_date=date(2025, 4, 2),
        fail_fast=False,
    )
    assert len(batch_res.quotes) == 1
    assert {e.failure_category for e in batch_res.item_errors} == {"HTTP_5XX", "HTTP_TIMEOUT"}


async def test_mfapi_overall_batch_deadline_cancels_outstanding_work() -> None:
    started = 0
    cancelled = 0

    class _SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal started, cancelled
            started += 1
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                cancelled += 1
                raise
            return httpx.Response(200, json={})

    slow_client = SecureProviderHttpClient(
        allowed_hosts=frozenset({"api.mfapi.in"}),
        transport=_SlowTransport(),
        dns_resolver=_public_dns,
    )
    adapter = MfapiNavAdapter(
        resilience=_DummyResilience(),  # type: ignore[arg-type]
        http_client=slow_client,
        max_concurrency=2,
        batch_timeout_seconds=0.05,
    )
    with pytest.raises(ProviderTransientError) as exc_dl:
        await adapter.fetch_prices_batch(
            provider_id=uuid4(),
            symbols={uuid4(): "118989", uuid4(): "118990", uuid4(): "118991", uuid4(): "118992"},
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 2),
            fail_fast=False,
        )
    assert exc_dl.value.failure_category == "BATCH_DEADLINE_EXCEEDED"
    assert started > 0
    assert cancelled == started
