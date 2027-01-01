"""Unit tests for Phase A3.1 AMFI NAVAll.txt and MFAPI adapters."""

from __future__ import annotations

import socket
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.accounting.services.market_data_providers import (
    AmfiNavAdapter,
    ProviderDataValidationError,
    ProviderSymbolNotFoundError,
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

    # Empty data raises ProviderSymbolNotFoundError
    with pytest.raises(ProviderSymbolNotFoundError):
        parse_mfapi_scheme_payload(
            payload={"meta": {"scheme_code": "001234"}, "status": "SUCCESS", "data": []},
            instrument_id=inst_id,
            provider_id=prov_id,
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 2),
            fetched_at=fetched,
        )
