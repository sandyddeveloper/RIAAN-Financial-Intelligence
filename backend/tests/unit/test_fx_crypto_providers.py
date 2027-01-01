"""Unit tests for Phase A5.1 RBI/FBIL, FRED FX, and CCXT Public Crypto adapters."""

from __future__ import annotations

import asyncio
import socket
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.accounting.services.market_data_providers import (
    CcxtPublicCryptoAdapter,
    FredFxAdapter,
    ProviderAuthError,
    ProviderDataValidationError,
    ProviderSymbolNotFoundError,
    ProviderTransientError,
    RbiDbieFxAdapter,
    SecureProviderHttpClient,
)
from app.accounting.services.market_data_providers.ccxt_public import (
    _resolve_crypto_pair,
    parse_crypto_klines_payload,
)
from app.accounting.services.market_data_providers.fred import (
    parse_fred_series_observations,
)
from app.accounting.services.market_data_providers.rbi_dbie import (
    fbil_publication_time_utc,
    is_rbi_business_day,
    parse_rbi_fx_payload,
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


def test_rbi_calendar_jpy_scaling_and_missing_business_day_fail_closed() -> None:
    # 2025-01-26 is Sunday/Republic Day (non-business); 2025-01-27 is Monday working day
    assert is_rbi_business_day(date(2025, 1, 26)) is False
    assert is_rbi_business_day(date(2025, 1, 27)) is True
    assert is_rbi_business_day(date(2025, 4, 1)) is False  # RBI annual closing holiday
    # Maharashtra NI Act holidays & September 2024/2025 reconciliation
    assert is_rbi_business_day(date(2024, 2, 19)) is False
    assert is_rbi_business_day(date(2024, 9, 16)) is True   # shifted to Sep 18
    assert is_rbi_business_day(date(2024, 9, 18)) is False
    assert is_rbi_business_day(date(2025, 9, 5)) is False   # Id-E-Milad 2025
    assert is_rbi_business_day(date(2025, 9, 8)) is True    # normal working day
    assert is_rbi_business_day(date(2026, 2, 19)) is False
    assert is_rbi_business_day(date(2026, 8, 26)) is False

    # Date-effective FBIL publication time: 08:00 UTC before 2025-01-06, 07:30 UTC from 2025-01-06
    assert fbil_publication_time_utc(date(2025, 1, 3)) == datetime(2025, 1, 3, 8, 0, tzinfo=timezone.utc)
    assert fbil_publication_time_utc(date(2025, 1, 6)) == datetime(2025, 1, 6, 7, 30, tzinfo=timezone.utc)

    # Uncovered dates outside 2024-01-01..2026-12-31 fail closed
    for uncovered in (date(2023, 12, 29), date(2027, 1, 4)):
        with pytest.raises(ProviderDataValidationError):
            is_rbi_business_day(uncovered)

    prov_id = uuid4()
    fetched = datetime(2025, 1, 27, 10, 0, tzinfo=timezone.utc)
    quotes = parse_rbi_fx_payload(
        payload=[
            {"processRunDate": "27-01-2025", "currencyPair": "USD / INR", "rate": "86.5000"},
            {"processRunDate": "27-01-2025", "currencyPair": "100 JPY / INR", "rate": "55.2000"},
        ],
        provider_id=prov_id,
        pairs=[("USD", "INR"), ("JPY", "INR")],
        from_date=date(2025, 1, 27),
        to_date=date(2025, 1, 27),
        expected_business_days=[date(2025, 1, 27)],
        fetched_at=fetched,
    )
    by_pair = {(q.base_currency, q.quote_currency): q for q in quotes}
    assert by_pair[("USD", "INR")].rate == Decimal("86.5000")
    assert by_pair[("USD", "INR")].rate_timestamp == datetime(2025, 1, 27, 7, 30, tzinfo=timezone.utc)
    # JPY is published per 100 JPY -> divided by 100
    assert by_pair[("JPY", "INR")].rate == Decimal("0.552000")

    # Missing expected business day fails closed (never treated as holiday)
    with pytest.raises(ProviderTransientError) as exc_miss:
        parse_rbi_fx_payload(
            payload=[],
            provider_id=prov_id,
            pairs=[("USD", "INR")],
            from_date=date(2025, 1, 27),
            to_date=date(2025, 1, 27),
            expected_business_days=[date(2025, 1, 27)],
            fetched_at=fetched,
        )
    assert exc_miss.value.failure_category == "ARCHIVE_MISSING_FOR_TRADING_DAY"

    # Non-positive rate rejected
    with pytest.raises(ProviderDataValidationError):
        parse_rbi_fx_payload(
            payload=[{"processRunDate": "27-01-2025", "currencyPair": "USD / INR", "rate": "0"}],
            provider_id=prov_id,
            pairs=[("USD", "INR")],
            from_date=date(2025, 1, 27),
            to_date=date(2025, 1, 27),
            expected_business_days=[date(2025, 1, 27)],
            fetched_at=fetched,
        )


async def test_rbi_adapter_holiday_only_returns_empty_and_unsupported_pair_fails() -> None:
    res = _CountingResilience()
    adapter = RbiDbieFxAdapter(
        resilience=res,  # type: ignore[arg-type]
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"www.fbil.org.in"}),
            transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
            dns_resolver=_public_dns,
        ),
    )
    # Weekend/holiday only -> 0 HTTP calls
    out = await adapter.fetch_fx_rates(
        provider_id=uuid4(),
        pairs=[("USD", "INR")],
        from_date=date(2025, 1, 25),
        to_date=date(2025, 1, 26),
    )
    assert out == []
    assert res.calls == 0

    with pytest.raises(ProviderSymbolNotFoundError):
        await adapter.fetch_fx_rates(
            provider_id=uuid4(),
            pairs=[("CHF", "INR")],
            from_date=date(2025, 1, 27),
            to_date=date(2025, 1, 27),
        )


async def test_fred_observations_cutoff_missing_dot_and_key_redaction() -> None:
    prov_id = uuid4()
    fetched = datetime(2025, 7, 2, 12, 0, tzinfo=timezone.utc)
    quotes = parse_fred_series_observations(
        payload={
            "observations": [
                {"date": "2025-07-03", "value": "85.40"},
                {"date": "2025-07-04", "value": "."},  # US Independence Day missing marker
            ]
        },
        base_currency="USD",
        quote_currency="INR",
        provider_id=prov_id,
        from_date=date(2025, 7, 3),
        to_date=date(2025, 7, 4),
        fetched_at=fetched,
    )
    assert len(quotes) == 1
    assert quotes[0].rate_date == date(2025, 7, 3)
    assert quotes[0].rate == Decimal("85.40")
    assert quotes[0].rate_timestamp == datetime(2025, 7, 3, 23, 59, 59, tzinfo=timezone.utc)

    # Missing API key raises ProviderAuthError
    res = _CountingResilience()
    adapter = FredFxAdapter(
        resilience=res,  # type: ignore[arg-type]
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"api.stlouisfed.org"}),
            transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
            dns_resolver=_public_dns,
        ),
    )
    with pytest.raises(ProviderAuthError):
        await adapter.fetch_fx_rates(
            provider_id=prov_id,
            pairs=[("USD", "INR")],
            from_date=date(2025, 7, 3),
            to_date=date(2025, 7, 3),
            api_key=None,
        )

    # Failed HTTP response does not leak FRED API key in exception message
    secret_key = "SUPER_SECRET_FRED_KEY_999"
    with pytest.raises(ProviderTransientError) as exc_http:
        await adapter.fetch_fx_rates(
            provider_id=prov_id,
            pairs=[("USD", "INR")],
            from_date=date(2025, 7, 3),
            to_date=date(2025, 7, 3),
            api_key=secret_key,
        )
    assert secret_key not in str(exc_http.value)
    assert res.calls == 1


async def test_crypto_millisecond_finality_ohlcv_currency_and_deadline() -> None:
    inst_id = uuid4()
    prov_id = uuid4()
    open_ms = int(datetime(2025, 7, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    close_ms = int(datetime(2025, 7, 1, 23, 59, 59, 999000, tzinfo=timezone.utc).timestamp() * 1000)
    kline = [[open_ms, "100000.00", "102000.00", "99500.00", "101500.00", "123.45", close_ms]]

    close_dt = datetime.fromtimestamp(close_ms / 1000.0, tz=timezone.utc)
    # 1ms before close & exact close -> NOT final EOD_CLOSE
    for not_final_ts in (close_dt - timedelta_ms(1), close_dt):
        assert (
            parse_crypto_klines_payload(
                payload=kline,
                pair="BTCUSDT",
                instrument_id=inst_id,
                provider_id=prov_id,
                from_date=date(2025, 7, 1),
                to_date=date(2025, 7, 1),
                fetched_at=not_final_ts,
                expected_currency="USD",
                allow_usdt_as_usd=True,
                allow_delayed=False,
            )
            == []
        )
        delayed = parse_crypto_klines_payload(
            payload=kline,
            pair="BTCUSDT",
            instrument_id=inst_id,
            provider_id=prov_id,
            from_date=date(2025, 7, 1),
            to_date=date(2025, 7, 1),
            fetched_at=not_final_ts,
            expected_currency="USD",
            allow_usdt_as_usd=True,
            allow_delayed=True,
        )
        assert len(delayed) == 1
        assert delayed[0].price_type == "DELAYED"
        assert delayed[0].price_timestamp <= not_final_ts

    # 1ms strictly after close (2025-07-02T00:00:00.000Z) -> EOD_CLOSE (when allow_usdt_as_usd=True)
    after_close = close_dt + timedelta_ms(1)
    eod = parse_crypto_klines_payload(
        payload=kline,
        pair="BTCUSDT",
        instrument_id=inst_id,
        provider_id=prov_id,
        from_date=date(2025, 7, 1),
        to_date=date(2025, 7, 1),
        fetched_at=after_close,
        expected_currency="USD",
        allow_usdt_as_usd=True,
        allow_delayed=False,
    )
    assert len(eod) == 1
    assert eod[0].price_type == "EOD_CLOSE"
    assert eod[0].currency == "USD"
    assert eod[0].price_timestamp == close_dt

    # Default allow_usdt_as_usd=False rejects BTCUSDT for USD-denominated instrument
    with pytest.raises(ProviderDataValidationError):
        parse_crypto_klines_payload(
            payload=kline,
            pair="BTCUSDT",
            instrument_id=inst_id,
            provider_id=prov_id,
            from_date=date(2025, 7, 1),
            to_date=date(2025, 7, 1),
            fetched_at=after_close,
            expected_currency="USD",
        )

    # Exact close_time_ms == open_time_ms + 86,399,999 invariant: early & late close fail closed
    for bad_close_ms in (close_ms - 1, close_ms + 1):
        bad_kline = [[open_ms, "100000.00", "102000.00", "99500.00", "101500.00", "123.45", bad_close_ms]]
        with pytest.raises(ProviderDataValidationError):
            parse_crypto_klines_payload(
                payload=bad_kline,
                pair="BTCUSDT",
                instrument_id=inst_id,
                provider_id=prov_id,
                from_date=date(2025, 7, 1),
                to_date=date(2025, 7, 1),
                fetched_at=after_close,
                expected_currency="USDT",
            )

    # Currency mismatch fails closed
    with pytest.raises(ProviderDataValidationError):
        parse_crypto_klines_payload(
            payload=kline,
            pair="BTCUSDT",
            instrument_id=inst_id,
            provider_id=prov_id,
            from_date=date(2025, 7, 1),
            to_date=date(2025, 7, 1),
            fetched_at=after_close,
            expected_currency="INR",
        )

    # Provider-scoped mapping: rejects arbitrary/unlisted symbols even if syntactically exchange-like (FOOBARUSDT)
    iid_map = uuid4()
    assert (
        _resolve_crypto_pair(
            inst_id=iid_map,
            raw_symbol="bitcoin",
            provider_symbol_overrides={},
            symbol_source="coingecko_id",
        )
        == "BTCUSDT"
    )
    assert (
        _resolve_crypto_pair(
            inst_id=iid_map,
            raw_symbol="FOOBARUSDT",
            provider_symbol_overrides={},
            symbol_source="provider_mapping",
        )
        == "FOOBARUSDT"
    )
    assert (
        _resolve_crypto_pair(
            inst_id=iid_map,
            raw_symbol="BTC-USD",
            provider_symbol_overrides={iid_map: "BTCINR"},
        )
        == "BTCINR"
    )
    for bad_sym, bad_src in [("BTC-USD", "coingecko_id"), ("FOOBARUSDT", "coingecko_id")]:
        with pytest.raises(ProviderSymbolNotFoundError):
            _resolve_crypto_pair(
                inst_id=iid_map,
                raw_symbol=bad_sym,
                provider_symbol_overrides={},
                symbol_source=bad_src,
            )

    # Batch deadline cancels outstanding crypto tasks
    cancelled = 0

    class _SlowCryptoTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal cancelled
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                cancelled += 1
                raise
            return httpx.Response(200, json=[])

    res = _CountingResilience()
    adapter = CcxtPublicCryptoAdapter(
        resilience=res,  # type: ignore[arg-type]
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"data-api.binance.vision"}),
            transport=_SlowCryptoTransport(),
            dns_resolver=_public_dns,
        ),
        max_concurrency=2,
        batch_timeout_seconds=0.05,
    )
    with pytest.raises(ProviderTransientError) as exc_dl:
        await adapter.fetch_prices_batch(
            provider_id=prov_id,
            symbols={uuid4(): "bitcoin", uuid4(): "ethereum", uuid4(): "solana"},
            from_date=date(2025, 7, 1),
            to_date=date(2025, 7, 1),
            fail_fast=False,
        )
    assert exc_dl.value.failure_category == "BATCH_DEADLINE_EXCEEDED"
    assert cancelled >= 1


def timedelta_ms(ms: int):
    from datetime import timedelta

    return timedelta(milliseconds=ms)
