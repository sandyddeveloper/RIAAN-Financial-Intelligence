"""PostgreSQL 18 integration tests for Phase A3.1 AMFI / MFAPI sync, limits, and accounting."""

from __future__ import annotations

import socket
from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from app.accounting.errors import InvalidFinancialValueError
from app.accounting.services.market_data_providers import (
    AmfiNavAdapter,
    KeyringSecretCipher,
    MarketDataSyncService,
    MfapiNavAdapter,
    ProviderRateLimitError,
    ProviderResilienceCoordinator,
    ProviderSsrfBlockedError,
    SecureProviderHttpClient,
    validate_provider_capabilities,
)
from app.core.security import hash_password
from app.db.models.accounting import (
    AssetCategory,
    FinancialInstrument,
    InstrumentIdentifier,
    PriceHistory,
)
from app.db.models.connections import DataProvider
from app.db.models.user import User
from cryptography.fernet import Fernet
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

_IST = timezone(timedelta(hours=5, minutes=30), name="IST")


def _public_dns(host: str, port: int, **_: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


async def _seed_a31_context(
    engine: AsyncEngine,
) -> tuple[UUID, UUID, UUID, UUID, UUID, str, str, str]:
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    uid = uuid4()
    base_num = (int(uid.hex[:6], 16) % 800000) + 100000
    c1, c2, c3 = str(base_num), str(base_num + 1), str(base_num + 2)
    async with factory() as s:
        s.add(
            User(
                id=uid,
                email=f"a31-{uid.hex[:8]}@riaan.local",
                password_hash=hash_password("A31SyncPass!9"),
                display_name="A31 User",
                role="owner",
            )
        )
        cat = AssetCategory(
            code=f"IN_MF_A31_{uid.hex[:6]}",
            name="Indian MF A31",
            asset_group="mutual_fund",
            default_allows_fractional=True,
            default_quantity_scale=4,
            default_valuation_basis="nav_eod",
            default_stale_hours=48,
        )
        s.add(cat)
        await s.flush()

        i1 = FinancialInstrument(
            category_id=cat.id,
            canonical_symbol=f"MF1_{uid.hex[:6]}",
            name="MF One",
            exchange_code="AMFI",
            currency="INR",
            country_code="IN",
            allows_fractional=True,
            quantity_scale=4,
            valuation_basis="nav_eod",
        )
        i2 = FinancialInstrument(
            category_id=cat.id,
            canonical_symbol=f"MF2_{uid.hex[:6]}",
            name="MF Two",
            exchange_code="AMFI",
            currency="INR",
            country_code="IN",
            allows_fractional=True,
            quantity_scale=4,
            valuation_basis="nav_eod",
        )
        i3 = FinancialInstrument(
            category_id=cat.id,
            canonical_symbol=f"MF3_{uid.hex[:6]}",
            name="MF Three",
            exchange_code="AMFI",
            currency="INR",
            country_code="IN",
            allows_fractional=True,
            quantity_scale=4,
            valuation_basis="nav_eod",
        )
        s.add_all([i1, i2, i3])
        await s.flush()
        s.add_all(
            [
                InstrumentIdentifier(
                    instrument_id=i1.id,
                    id_type="amfi_code",
                    id_value=c1,
                    effective_from=date(2020, 1, 1),
                ),
                InstrumentIdentifier(
                    instrument_id=i2.id,
                    id_type="amfi_code",
                    id_value=c2,
                    effective_from=date(2020, 1, 1),
                ),
                InstrumentIdentifier(
                    instrument_id=i3.id,
                    id_type="amfi_code",
                    id_value=c3,
                    effective_from=date(2020, 1, 1),
                ),
            ]
        )
        await s.commit()

    return uid, cat.id, i1.id, i2.id, i3.id, c1, c2, c3


async def test_a31_capabilities_boundaries_and_audit_without_network_pg(
    db_engine: AsyncEngine,
) -> None:
    uid, _, i1_id, _, _, _, _, _ = await _seed_a31_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    keyring = KeyringSecretCipher({1: Fernet.generate_key().decode("utf-8")}, primary_version=1)
    svc = MarketDataSyncService(factory, keyring=keyring)

    # Verify seeded capabilities_json from migration 0009
    async with factory() as s:
        amfi_p = (
            await s.execute(select(DataProvider).where(DataProvider.code == "amfi_nav"))
        ).scalar_one()
        mfapi_p = (
            await s.execute(select(DataProvider).where(DataProvider.code == "mfapi"))
        ).scalar_one()
        amfi_caps = validate_provider_capabilities(amfi_p.capabilities_json)
        mfapi_caps = validate_provider_capabilities(mfapi_p.capabilities_json)
        assert amfi_caps.supports_historical_backfill is False
        assert amfi_caps.max_batch_symbols == 500
        assert mfapi_caps.supports_historical_backfill is True
        assert mfapi_caps.max_lookback_days == 3650

    calls = 0

    def _never_called(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, text="")

    amfi_adapter = AmfiNavAdapter(
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"www.amfiindia.com"}),
            transport=httpx.MockTransport(_never_called),
            dns_resolver=_public_dns,
        )
    )
    mfapi_adapter = MfapiNavAdapter(
        resilience=ProviderResilienceCoordinator(factory),
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"api.mfapi.in"}),
            transport=httpx.MockTransport(_never_called),
            dns_resolver=_public_dns,
        ),
    )

    today_ist = datetime.now(_IST).date()

    # 1. Future to_date rejected with durable FAILED audit & sync_run_id, zero network calls
    with pytest.raises(InvalidFinancialValueError) as exc_fut:
        await svc.sync_prices(
            user_id=uid,
            adapter=amfi_adapter,
            instrument_ids=[i1_id],
            preferred_id_types=("amfi_code",),
            from_date=today_ist + timedelta(days=1),
            to_date=today_ist + timedelta(days=1),
        )
    assert getattr(exc_fut.value, "sync_run_id", None) is not None

    # 2. AMFI historical backfill (>3 days old or multi-day) rejected without network calls
    with pytest.raises(InvalidFinancialValueError) as exc_hist:
        await svc.sync_prices(
            user_id=uid,
            adapter=amfi_adapter,
            instrument_ids=[i1_id],
            preferred_id_types=("amfi_code",),
            from_date=today_ist - timedelta(days=4),
            to_date=today_ist - timedelta(days=4),
        )
    assert getattr(exc_hist.value, "failure_category", None) == "UNSUPPORTED_HISTORICAL_BACKFILL"

    # 3. MFAPI max_lookback_days=3650: 3651 days rejected, zero network calls
    with pytest.raises(InvalidFinancialValueError) as exc_lb:
        await svc.sync_prices(
            user_id=uid,
            adapter=mfapi_adapter,
            instrument_ids=[i1_id],
            preferred_id_types=("amfi_code",),
            from_date=today_ist - timedelta(days=3650),
            to_date=today_ist,
        )
    assert getattr(exc_lb.value, "failure_category", None) == "CAPABILITY_LIMIT_EXCEEDED"
    assert calls == 0


async def test_a31_mfapi_per_scheme_rate_limit_fatal_errors_and_five_accounting_cases_pg(
    db_engine: AsyncEngine,
) -> None:
    uid, _, i1_id, i2_id, i3_id, c1, c2, _c3 = await _seed_a31_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    keyring = KeyringSecretCipher({1: Fernet.generate_key().decode("utf-8")}, primary_version=1)
    coord = ProviderResilienceCoordinator(factory)
    svc = MarketDataSyncService(factory, keyring=keyring, resilience=coord)

    today_ist = datetime.now(_IST).date()
    d1 = today_ist - timedelta(days=2)
    d2 = today_ist - timedelta(days=1)
    d1_str = d1.strftime("%d-%m-%Y")
    d2_str = d2.strftime("%d-%m-%Y")
    holiday_d = today_ist - timedelta(days=10)

    http_calls: list[str] = []

    def _mfapi_handler(request: httpx.Request) -> httpx.Response:
        http_calls.append(request.url.path)
        if request.url.path.endswith(f"/{c1}"):
            return httpx.Response(
                200,
                json={
                    "meta": {"scheme_code": c1},
                    "status": "SUCCESS",
                    "data": [
                        {"date": d1_str, "nav": "100.00"},
                        {"date": d2_str, "nav": "102.00"},
                    ],
                },
            )
        if request.url.path.endswith(f"/{c2}"):
            return httpx.Response(
                200,
                json={
                    "meta": {"scheme_code": c2},
                    "status": "SUCCESS",
                    "data": [{"date": d1_str, "nav": "200.00"}],
                },
            )
        return httpx.Response(404)

    mfapi_adapter = MfapiNavAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"api.mfapi.in"}),
            transport=httpx.MockTransport(_mfapi_handler),
            dns_resolver=_public_dns,
        ),
    )

    # Case 1: 1 scheme with 2 NAV observations -> COMPLETED (requested=2, ingested=2, skipped=0, error=0)
    r1 = await svc.sync_prices(
        user_id=uid,
        adapter=mfapi_adapter,
        instrument_ids=[i1_id],
        preferred_id_types=("amfi_code",),
        from_date=d1,
        to_date=d2,
    )
    assert r1.status == "COMPLETED"
    assert (r1.requested_count, r1.ingested_count, r1.skipped_count, r1.error_count) == (2, 2, 0, 0)

    # Case 5: Re-fetch same observations -> all skipped as unchanged/duplicates (requested=2, ingested=0, skipped=2, error=0)
    r_dup = await svc.sync_prices(
        user_id=uid,
        adapter=mfapi_adapter,
        instrument_ids=[i1_id],
        preferred_id_types=("amfi_code",),
        from_date=d1,
        to_date=d2,
    )
    assert r_dup.status == "COMPLETED"
    assert (
        r_dup.requested_count,
        r_dup.ingested_count,
        r_dup.skipped_count,
        r_dup.error_count,
    ) == (2, 0, 2, 0)

    # Case 2: Valid scheme with 0 observations in holiday range -> COMPLETED (0, 0, 0, 0)
    r_zero = await svc.sync_prices(
        user_id=uid,
        adapter=mfapi_adapter,
        instrument_ids=[i1_id],
        preferred_id_types=("amfi_code",),
        from_date=holiday_d,
        to_date=holiday_d,
    )
    assert r_zero.status == "COMPLETED"
    assert (
        r_zero.requested_count,
        r_zero.ingested_count,
        r_zero.skipped_count,
        r_zero.error_count,
    ) == (0, 0, 0, 0)

    # Case 3: 1 success (i2, 1 quote) + 1 missing 404 (i3) with fail_fast=False -> PARTIAL (2, 1, 0, 1)
    r_part = await svc.sync_prices(
        user_id=uid,
        adapter=mfapi_adapter,
        instrument_ids=[i2_id, i3_id],
        preferred_id_types=("amfi_code",),
        from_date=d1,
        to_date=d2,
        fail_fast=False,
    )
    assert r_part.status == "PARTIAL"
    assert (
        r_part.requested_count,
        r_part.ingested_count,
        r_part.skipped_count,
        r_part.error_count,
    ) == (2, 1, 0, 1)

    # Case 4: All schemes failing (i3 only) -> FAILED
    r_all_fail = await svc.sync_prices(
        user_id=uid,
        adapter=mfapi_adapter,
        instrument_ids=[i3_id],
        preferred_id_types=("amfi_code",),
        from_date=d1,
        to_date=d2,
        fail_fast=False,
    )
    assert r_all_fail.status == "FAILED"
    assert r_all_fail.error_count == 1

    # Verify per-scheme rate limiting: with rpm=1 and 2 schemes, 2nd scheme hits ProviderRateLimitError (fatal FAILED, never PARTIAL)
    async with factory() as s:
        await s.execute(
            update(DataProvider)
            .where(DataProvider.code == "mfapi")
            .values(rate_limit_rpm=1, rate_window_count=0, rate_window_started_at=None)
        )
        await s.commit()

    with pytest.raises(ProviderRateLimitError):
        await svc.sync_prices(
            user_id=uid,
            adapter=mfapi_adapter,
            instrument_ids=[i1_id, i2_id],
            preferred_id_types=("amfi_code",),
            from_date=d1,
            to_date=d2,
            fail_fast=False,
        )

    # Fatal SSRF error remains fatal even when fail_fast=False
    ssrf_adapter = MfapiNavAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"api.mfapi.in"}),
            transport=httpx.MockTransport(_mfapi_handler),
            dns_resolver=lambda h, p, **_: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p))],
        ),
    )
    async with factory() as s:
        await s.execute(
            update(DataProvider)
            .where(DataProvider.code == "mfapi")
            .values(rate_limit_rpm=30, rate_window_count=0, rate_window_started_at=None)
        )
        await s.commit()

    with pytest.raises(ProviderSsrfBlockedError):
        await svc.sync_prices(
            user_id=uid,
            adapter=ssrf_adapter,
            instrument_ids=[i1_id],
            preferred_id_types=("amfi_code",),
            from_date=d1,
            to_date=d1,
            fail_fast=False,
        )

    # Verify AMFI daily snapshot exact 3-day boundary works cleanly
    amfi_txt = (
        "Scheme Code;ISIN Div Payout/ISIN Growth;ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date\n"
        f"{c1};INF209K01157;-;Sample Fund;105.5000;{(today_ist - timedelta(days=3)).strftime('%d-%b-%Y')}\n"
    )
    amfi_adapter = AmfiNavAdapter(
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"www.amfiindia.com"}),
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, text=amfi_txt)),
            dns_resolver=_public_dns,
        )
    )
    b_day = today_ist - timedelta(days=3)
    r_amfi = await svc.sync_prices(
        user_id=uid,
        adapter=amfi_adapter,
        instrument_ids=[i1_id],
        preferred_id_types=("amfi_code",),
        from_date=b_day,
        to_date=b_day,
    )
    assert r_amfi.status == "COMPLETED"
    assert r_amfi.ingested_count == 1

    async with factory() as s:
        ph_rows = list(
            (await s.execute(select(PriceHistory).where(PriceHistory.instrument_id == i1_id)))
            .scalars()
            .all()
        )
        assert len(ph_rows) >= 3
        assert all(r.interval == "NAV" and r.price_type == "NAV" and not r.is_adjusted for r in ph_rows)
