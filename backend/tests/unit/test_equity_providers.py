"""Unit tests for Phase A4.1 calendars, NseBhavcopyAdapter, and YfinanceEquityAdapter."""

from __future__ import annotations

import asyncio
import io
import socket
import zipfile
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.accounting.services.market_data_providers import (
    NseBhavcopyAdapter,
    ProviderDataValidationError,
    ProviderSymbolNotFoundError,
    ProviderTransientError,
    SecureProviderHttpClient,
    YfinanceEquityAdapter,
)
from app.accounting.services.market_data_providers.calendars import (
    is_trading_session,
    resolve_exchange_calendar,
    session_close_utc,
    session_date_from_epoch,
)
from app.accounting.services.market_data_providers.nse_bhavcopy import (
    parse_nse_bhavcopy_bytes,
)
from app.accounting.services.market_data_providers.yfinance_equity import (
    parse_yfinance_chart_payload,
)

pytestmark = pytest.mark.unit


def _public_dns(host: str, port: int, **_: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


class _CountingResilience:
    def __init__(self) -> None:
        self.calls = 0

    async def execute_with_retry(self, *, provider_id, operation):  # type: ignore[no-untyped-def]
        self.calls += 1
        return await operation()


def _make_zip_bytes(filename: str, content: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, content.encode("utf-8"))
    return buf.getvalue()


def test_exchange_calendar_dst_early_close_and_fail_closed() -> None:
    # US EDT (summer: 16:00 EDT = 20:00 UTC) vs EST (winter: 16:00 EST = 21:00 UTC)
    assert session_close_utc("NYSE", date(2025, 7, 1)) == datetime(
        2025, 7, 1, 20, 0, tzinfo=timezone.utc
    )
    assert session_close_utc("NASDAQ", date(2025, 1, 15)) == datetime(
        2025, 1, 15, 21, 0, tzinfo=timezone.utc
    )
    # US Black Friday early close (13:00 EST = 18:00 UTC)
    assert session_close_utc("NYSE", date(2024, 11, 29)) == datetime(
        2024, 11, 29, 18, 0, tzinfo=timezone.utc
    )
    # UK LSE BST (16:30 BST = 15:30 UTC) vs GMT (16:30 GMT = 16:30 UTC)
    assert session_close_utc("LSE", date(2025, 7, 1)) == datetime(
        2025, 7, 1, 15, 30, tzinfo=timezone.utc
    )
    assert session_close_utc("LSE", date(2025, 1, 15)) == datetime(
        2025, 1, 15, 16, 30, tzinfo=timezone.utc
    )
    # EU XETRA CEST (17:30 CEST = 15:30 UTC)
    assert session_close_utc("XETRA", date(2025, 7, 1)) == datetime(
        2025, 7, 1, 15, 30, tzinfo=timezone.utc
    )
    # India NSE (15:30 IST = 10:00 UTC) and Republic Day holiday
    assert is_trading_session("NSE", date(2025, 1, 26)) is False
    assert session_close_utc("NSE", date(2025, 1, 27)) == datetime(
        2025, 1, 27, 10, 0, tzinfo=timezone.utc
    )
    # Session date from UTC epoch (2025-07-01 13:30 UTC = 09:30 EDT on 2025-07-01)
    assert session_date_from_epoch("NMS", int(datetime(2025, 7, 1, 13, 30, tzinfo=timezone.utc).timestamp())) == date(2025, 7, 1)

    # Unknown exchange fails closed
    with pytest.raises(ProviderDataValidationError):
        resolve_exchange_calendar("UNKNOWN_EXCHANGE")


def test_nse_bhavcopy_udiff_legacy_series_and_ohlc_validation() -> None:
    inst_eq = uuid4()
    inst_be = uuid4()
    prov_id = uuid4()
    fetched = datetime(2025, 1, 27, 13, 0, tzinfo=timezone.utc)

    udiff_csv = (
        "TradDt,TckrSymb,SctySrs,ISIN,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol\n"
        "2025-01-27,RELIANCE,N1,INE002A01018,1000,1010,990,1005,100\n"
        "2025-01-27,RELIANCE,BE,INE002A01018,1250,1260,1240,1255,500\n"
        "2025-01-27,RELIANCE,EQ,INE002A01018,1251,1265,1245,1260.50,123456\n"
        "2025-01-27,ILLIQ,BE,INE999A01011,50.00,50.00,50.00,50.00,0\n"
    )
    zip_bytes = _make_zip_bytes("BhavCopy_NSE_CM_0_0_0_20250127_F_0000.csv", udiff_csv)
    quotes, matched = parse_nse_bhavcopy_bytes(
        raw_bytes=zip_bytes,
        trading_date=date(2025, 1, 27),
        symbols={inst_eq: "INE002A01018", inst_be: "ILLIQ"},
        provider_id=prov_id,
        fetched_at=fetched,
    )
    assert matched == {inst_eq, inst_be}
    by_id = {q.instrument_id: q for q in quotes}
    # EQ selected over BE & N1 excluded
    assert by_id[inst_eq].close_price == Decimal("1260.50")
    assert by_id[inst_eq].is_adjusted is False
    assert by_id[inst_eq].price_type == "EOD_CLOSE"
    assert by_id[inst_eq].price_timestamp == datetime(2025, 1, 27, 10, 0, tzinfo=timezone.utc)
    # Zero-volume BE accepted when OHLC valid
    assert by_id[inst_be].volume == Decimal("0")

    # Legacy CM format
    legacy_csv = (
        "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,TOTTRDQTY,TIMESTAMP,ISIN\n"
        "TCS,EQ,3800,3850,3790,3825.25,9999,15-JAN-2024,INE467B01029\n"
    )
    q_leg, _ = parse_nse_bhavcopy_bytes(
        raw_bytes=legacy_csv.encode("utf-8"),
        trading_date=date(2024, 1, 15),
        symbols={inst_eq: "TCS"},
        provider_id=prov_id,
        fetched_at=fetched,
    )
    assert len(q_leg) == 1
    assert q_leg[0].close_price == Decimal("3825.25")

    # Duplicate rows in same highest series fail closed
    dup_csv = (
        "TradDt,TckrSymb,SctySrs,ISIN,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol\n"
        "2025-01-27,RELIANCE,EQ,INE002A01018,1251,1265,1245,1260,100\n"
        "2025-01-27,RELIANCE,EQ,INE002A01018,1251,1265,1245,1261,100\n"
    )
    with pytest.raises(ProviderDataValidationError):
        parse_nse_bhavcopy_bytes(
            raw_bytes=dup_csv.encode("utf-8"),
            trading_date=date(2025, 1, 27),
            symbols={inst_eq: "RELIANCE"},
            provider_id=prov_id,
            fetched_at=fetched,
        )

    # OHLC invariant violation (low > close) rejected
    bad_ohlc = (
        "TradDt,TckrSymb,SctySrs,ISIN,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol\n"
        "2025-01-27,RELIANCE,EQ,INE002A01018,1251,1265,1262,1260,100\n"
    )
    with pytest.raises(ProviderDataValidationError):
        parse_nse_bhavcopy_bytes(
            raw_bytes=bad_ohlc.encode("utf-8"),
            trading_date=date(2025, 1, 27),
            symbols={inst_eq: "RELIANCE"},
            provider_id=prov_id,
            fetched_at=fetched,
        )


async def test_nse_adapter_holiday_missing_archive_and_permit_counts() -> None:
    resilience = _CountingResilience()
    inst_id = uuid4()
    prov_id = uuid4()

    # Confirmed holiday (2025-01-26 Sunday/Republic Day) -> 0 HTTP calls, 0 permits
    adapter_hol = NseBhavcopyAdapter(
        resilience=resilience,  # type: ignore[arg-type]
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"nsearchives.nseindia.com"}),
            transport=httpx.MockTransport(lambda _r: httpx.Response(404)),
            dns_resolver=_public_dns,
        ),
        now_provider=lambda: datetime(2025, 1, 28, 14, 0, tzinfo=timezone.utc),
    )
    res_hol = await adapter_hol.fetch_prices_batch(
        provider_id=prov_id,
        symbols={inst_id: "RELIANCE"},
        from_date=date(2025, 1, 25),
        to_date=date(2025, 1, 26),
    )
    assert res_hol.quotes == []
    assert resilience.calls == 0

    # Confirmed trading day returning 404 -> ARCHIVE_MISSING_FOR_TRADING_DAY (never holiday!)
    with pytest.raises(ProviderTransientError) as exc_miss:
        await adapter_hol.fetch_prices_batch(
            provider_id=prov_id,
            symbols={inst_id: "RELIANCE"},
            from_date=date(2025, 1, 27),
            to_date=date(2025, 1, 27),
            fail_fast=False,
        )
    assert exc_miss.value.failure_category == "ARCHIVE_MISSING_FOR_TRADING_DAY"
    assert resilience.calls == 1

    # Today before 18:00 IST -> ARCHIVE_NOT_YET_PUBLISHED
    adapter_early = NseBhavcopyAdapter(
        resilience=resilience,  # type: ignore[arg-type]
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"nsearchives.nseindia.com"}),
            transport=httpx.MockTransport(lambda _r: httpx.Response(404)),
            dns_resolver=_public_dns,
        ),
        now_provider=lambda: datetime(2025, 1, 27, 11, 0, tzinfo=timezone.utc),  # 16:30 IST
    )
    with pytest.raises(ProviderTransientError) as exc_pub:
        await adapter_early.fetch_prices_batch(
            provider_id=prov_id,
            symbols={inst_id: "RELIANCE"},
            from_date=date(2025, 1, 27),
            to_date=date(2025, 1, 27),
        )
    assert exc_pub.value.failure_category == "ARCHIVE_NOT_YET_PUBLISHED"


def test_yfinance_unadjusted_gbp_scaling_and_error_cases() -> None:
    inst_id = uuid4()
    prov_id = uuid4()
    fetched = datetime(2025, 7, 2, 12, 0, tzinfo=timezone.utc)
    ts_us = int(datetime(2025, 7, 1, 13, 30, tzinfo=timezone.utc).timestamp())

    # adjclose differs from close -> must use unadjusted quote[0].close and is_adjusted=False
    us_payload = {
        "chart": {
            "result": [
                {
                    "meta": {"exchangeName": "NMS", "currency": "USD"},
                    "timestamp": [ts_us],
                    "indicators": {
                        "quote": [
                            {
                                "open": [200.0],
                                "high": [205.0],
                                "low": [199.0],
                                "close": [204.25],
                                "volume": [10000],
                            }
                        ],
                        "adjclose": [{"adjclose": [102.125]}],
                    },
                }
            ],
            "error": None,
        }
    }
    quotes = parse_yfinance_chart_payload(
        payload=us_payload,
        instrument_id=inst_id,
        provider_id=prov_id,
        from_date=date(2025, 7, 1),
        to_date=date(2025, 7, 1),
        fetched_at=fetched,
        expected_currency="USD",
    )
    assert len(quotes) == 1
    assert quotes[0].close_price == Decimal("204.25")
    assert quotes[0].is_adjusted is False
    assert quotes[0].price_timestamp == datetime(2025, 7, 1, 20, 0, tzinfo=timezone.utc)
    assert quotes[0].fetched_at == fetched

    # GBp/pence scaling -> GBP when expected_currency == "GBP"
    ts_uk = int(datetime(2025, 7, 1, 8, 0, tzinfo=timezone.utc).timestamp())
    uk_payload = {
        "chart": {
            "result": [
                {
                    "meta": {"exchangeName": "LSE", "currency": "GBp"},
                    "timestamp": [ts_uk],
                    "indicators": {
                        "quote": [
                            {
                                "open": [1500],
                                "high": [1550],
                                "low": [1490],
                                "close": [1525],
                                "volume": [500],
                            }
                        ]
                    },
                }
            ],
            "error": None,
        }
    }
    uk_quotes = parse_yfinance_chart_payload(
        payload=uk_payload,
        instrument_id=inst_id,
        provider_id=prov_id,
        from_date=date(2025, 7, 1),
        to_date=date(2025, 7, 1),
        fetched_at=fetched,
        expected_currency="GBP",
    )
    assert uk_quotes[0].currency == "GBP"
    assert uk_quotes[0].close_price == Decimal("15.25")

    # Currency mismatch fails closed
    with pytest.raises(ProviderDataValidationError):
        parse_yfinance_chart_payload(
            payload=uk_payload,
            instrument_id=inst_id,
            provider_id=prov_id,
            from_date=date(2025, 7, 1),
            to_date=date(2025, 7, 1),
            fetched_at=fetched,
            expected_currency="USD",
        )

    # Not found error
    with pytest.raises(ProviderSymbolNotFoundError):
        parse_yfinance_chart_payload(
            payload={"chart": {"result": None, "error": {"code": "Not Found", "description": "No data found"}}},
            instrument_id=inst_id,
            provider_id=prov_id,
            from_date=date(2025, 7, 1),
            to_date=date(2025, 7, 1),
            fetched_at=fetched,
        )


async def test_yfinance_per_symbol_permits_and_batch_deadline() -> None:
    resilience = _CountingResilience()
    cancelled = 0

    class _SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal cancelled
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                cancelled += 1
                raise
            return httpx.Response(200, json={})

    adapter = YfinanceEquityAdapter(
        resilience=resilience,  # type: ignore[arg-type]
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"query1.finance.yahoo.com"}),
            transport=_SlowTransport(),
            dns_resolver=_public_dns,
        ),
        max_concurrency=2,
        batch_timeout_seconds=0.05,
    )
    with pytest.raises(ProviderTransientError) as exc_dl:
        await adapter.fetch_prices_batch(
            provider_id=uuid4(),
            symbols={uuid4(): "AAPL", uuid4(): "MSFT", uuid4(): "VOD.L"},
            from_date=date(2025, 7, 1),
            to_date=date(2025, 7, 1),
            fail_fast=False,
        )
    assert exc_dl.value.failure_category == "BATCH_DEADLINE_EXCEEDED"
    assert resilience.calls >= 1
    assert cancelled >= 1
