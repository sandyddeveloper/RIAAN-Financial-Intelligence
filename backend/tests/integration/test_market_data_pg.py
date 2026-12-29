"""PostgreSQL 18 integration tests for Stage 1 Market Data Foundation."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from app.accounting.errors import (
    CurrencyMismatchError,
    InvalidFinancialValueError,
)
from app.accounting.schemas.market_data import IngestFxRateRequest, IngestPriceRequest
from app.accounting.services.market_data_service import MarketDataService
from app.core.exceptions import NotFoundError
from app.db.models.accounting import (
    AssetCategory,
    CurrencyExchangeRate,
    FinancialInstrument,
    PriceHistory,
)
from app.db.models.connections import DataProvider
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_market_data_price_and_fx_ingestion_idempotency_backfill_and_concurrency(
    db_engine: AsyncEngine,
) -> None:
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as s_seed:
        async with s_seed.begin():
            await s_seed.execute(
                text(
                    "TRUNCATE TABLE price_history, currency_exchange_rates, "
                    "financial_instruments RESTART IDENTITY CASCADE"
                )
            )
            eq_cat = (
                await s_seed.execute(select(AssetCategory).where(AssetCategory.code == "IN_EQUITY"))
            ).scalar_one()
            inst = FinancialInstrument(
                category_id=eq_cat.id,
                canonical_symbol="MD_INFY",
                name="Infosys MD Test",
                exchange_code="NSE",
                currency="INR",
                quantity_scale=0,
                allows_fractional=False,
                valuation_basis="market_close",
                allows_short=False,
            )
            s_seed.add(inst)
            prov_enabled = (
                await s_seed.execute(select(DataProvider).where(DataProvider.code == "nse_bhavcopy"))
            ).scalar_one_or_none()
            if prov_enabled is None:
                prov_enabled = DataProvider(
                    id=uuid4(),
                    code="nse_bhavcopy",
                    name="NSE Bhavcopy",
                    category="free",
                    is_enabled=True,
                )
                s_seed.add(prov_enabled)

            prov_disabled = DataProvider(
                id=uuid4(),
                code="disabled_md_test",
                name="Disabled MD Test",
                category="free",
                is_enabled=False,
            )
            prov_open = DataProvider(
                id=uuid4(),
                code="open_cb_md_test",
                name="Open Circuit MD Test",
                category="free",
                is_enabled=True,
                circuit_state="open",
            )
            s_seed.add_all([prov_disabled, prov_open])
            await s_seed.flush()
            inst_id = inst.id

    # 1. Validation rejections (currency mismatch, disabled provider, open circuit, high < low).
    async with factory() as s_val:
        svc = MarketDataService(s_val)
        with pytest.raises(CurrencyMismatchError):
            await svc.ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_id,
                    provider_code="nse_bhavcopy",
                    price_date=date(2026, 12, 20),
                    price_timestamp=datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc),
                    interval="1D",
                    price_type="EOD_CLOSE",
                    close_price="1800.00",
                    currency="USD",
                )
            )
        with pytest.raises(InvalidFinancialValueError):
            await svc.ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_id,
                    provider_code="disabled_md_test",
                    price_date=date(2026, 12, 20),
                    price_timestamp=datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc),
                    interval="1D",
                    price_type="EOD_CLOSE",
                    close_price="1800.00",
                    currency="INR",
                )
            )
        with pytest.raises(InvalidFinancialValueError):
            await svc.ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_id,
                    provider_code="open_cb_md_test",
                    price_date=date(2026, 12, 20),
                    price_timestamp=datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc),
                    interval="1D",
                    price_type="EOD_CLOSE",
                    close_price="1800.00",
                    currency="INR",
                )
            )
        with pytest.raises(InvalidFinancialValueError):
            await svc.ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_id,
                    provider_code="nse_bhavcopy",
                    price_date=date(2026, 12, 20),
                    price_timestamp=datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc),
                    interval="1D",
                    price_type="EOD_CLOSE",
                    high_price="1790.00",
                    low_price="1800.00",
                    close_price="1795.00",
                    currency="INR",
                )
            )
        # Complete OHLC containment rejections: open > high, close > high, open < low, close < low.
        for bad_ohlc in (
            {"open_price": "190.00", "high_price": "180.00", "low_price": "170.00", "close_price": "175.00"},
            {"open_price": "175.00", "high_price": "180.00", "low_price": "170.00", "close_price": "185.00"},
            {"open_price": "165.00", "high_price": "180.00", "low_price": "170.00", "close_price": "175.00"},
            {"open_price": "175.00", "high_price": "180.00", "low_price": "170.00", "close_price": "165.00"},
        ):
            with pytest.raises(InvalidFinancialValueError):
                await svc.ingest_price(
                    req=IngestPriceRequest(
                        instrument_id=inst_id,
                        provider_code="nse_bhavcopy",
                        price_date=date(2026, 12, 20),
                        price_timestamp=datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc),
                        interval="1D",
                        price_type="EOD_CLOSE",
                        currency="INR",
                        **bad_ohlc,
                    )
                )
        with pytest.raises(NotFoundError):
            await svc.ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_id,
                    provider_code="unknown_provider_xyz",
                    price_date=date(2026, 12, 20),
                    price_timestamp=datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc),
                    interval="1D",
                    price_type="EOD_CLOSE",
                    close_price="1800.00",
                    currency="INR",
                )
            )

    # 2. Happy path + duplicate idempotent upsert + out-of-order backfill + adjusted isolation.
    t2 = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    async with factory() as s_p:
        async with s_p.begin():
            svc = MarketDataService(s_p)
            out_t2, created_t2 = await svc.ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_id,
                    provider_code="nse_bhavcopy",
                    price_date=date(2026, 12, 22),
                    price_timestamp=t2,
                    interval="1D",
                    price_type="EOD_CLOSE",
                    close_price="1850.50",
                    currency="INR",
                )
            )
            assert created_t2 is True
            assert out_t2.is_latest is True
            assert out_t2.close_price == "1850.5000000000"
            assert out_t2.checksum_sha256 is not None and len(out_t2.checksum_sha256) == 64

            # Duplicate key updates in place without creating a second row.
            out_dup, created_dup = await svc.ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_id,
                    provider_code="nse_bhavcopy",
                    price_date=date(2026, 12, 22),
                    price_timestamp=t2,
                    interval="1D",
                    price_type="EOD_CLOSE",
                    close_price="1851.00",
                    currency="INR",
                )
            )
            assert created_dup is False
            assert out_dup.id == out_t2.id
            assert out_dup.is_latest is True
            assert out_dup.close_price == "1851.0000000000"

            # Older backfill quote T1 < T2 must NOT steal is_latest from T2.
            out_t1, created_t1 = await svc.ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_id,
                    provider_code="nse_bhavcopy",
                    price_date=date(2026, 12, 21),
                    price_timestamp=t1,
                    interval="1D",
                    price_type="EOD_CLOSE",
                    close_price="1820.00",
                    currency="INR",
                )
            )
            assert created_t1 is True
            assert out_t1.is_latest is False

            # Adjusted quote (is_adjusted=True) maintains its own is_latest independently.
            out_adj, created_adj = await svc.ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_id,
                    provider_code="nse_bhavcopy",
                    price_date=date(2026, 12, 22),
                    price_timestamp=t2,
                    interval="1D",
                    price_type="EOD_CLOSE",
                    is_adjusted=True,
                    close_price="1851.00",
                    currency="INR",
                )
            )
            assert created_adj is True
            assert out_adj.is_latest is True

    # 3. Concurrent price ingestion across separate sessions: only newest timestamp holds is_latest.
    t3 = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)
    t4 = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)

    async def _ingest_p(ts: datetime, d: date, px: str) -> int:
        async with factory() as s_c:
            async with s_c.begin():
                out, _ = await MarketDataService(s_c).ingest_price(
                    req=IngestPriceRequest(
                        instrument_id=inst_id,
                        provider_code="nse_bhavcopy",
                        price_date=d,
                        price_timestamp=ts,
                        interval="1D",
                        price_type="EOD_CLOSE",
                        close_price=px,
                        currency="INR",
                    )
                )
                return out.id

    await asyncio.gather(
        _ingest_p(t3, date(2026, 12, 23), "1860.00"),
        _ingest_p(t4, date(2026, 12, 24), "1870.00"),
    )

    async with factory() as s_chk:
        latest_unadj = (
            await s_chk.execute(
                select(PriceHistory).where(
                    PriceHistory.instrument_id == inst_id,
                    PriceHistory.is_adjusted.is_(False),
                    PriceHistory.is_latest.is_(True),
                )
            )
        ).scalars().all()
        assert len(latest_unadj) == 1
        assert latest_unadj[0].price_timestamp == t4
        assert latest_unadj[0].close_price == Decimal("1870.0000000000")

    # 4. FX ingestion: directional pair, String(10) stablecoin ticker, backfill, and concurrency.
    async with factory() as s_fx:
        async with s_fx.begin():
            fx_svc = MarketDataService(s_fx)
            with pytest.raises(InvalidFinancialValueError):
                await fx_svc.ingest_fx_rate(
                    req=IngestFxRateRequest(
                        base_currency="USD",
                        quote_currency="INR",
                        rate="84.00",
                        rate_date=date(2026, 12, 24),
                        rate_timestamp=t4,
                        rate_type="INVERSE_DERIVED",
                        provider_code="nse_bhavcopy",
                    )
                )
            usdt_out, usdt_created = await fx_svc.ingest_fx_rate(
                req=IngestFxRateRequest(
                    base_currency="USDT",
                    quote_currency="USD",
                    rate="1.0002000000",
                    rate_date=date(2026, 12, 24),
                    rate_timestamp=t4,
                    rate_type="SPOT",
                    provider_code="nse_bhavcopy",
                )
            )
            assert usdt_created is True
            assert usdt_out.is_latest is True
            assert usdt_out.rate == "1.0002000000"

    async def _ingest_fx(ts: datetime, d: date, rate: str) -> int:
        async with factory() as s_fc:
            async with s_fc.begin():
                out, _ = await MarketDataService(s_fc).ingest_fx_rate(
                    req=IngestFxRateRequest(
                        base_currency="USD",
                        quote_currency="INR",
                        rate=rate,
                        rate_date=d,
                        rate_timestamp=ts,
                        rate_type="REFERENCE_EOD",
                        provider_code="nse_bhavcopy",
                    )
                )
                return out.id

    await asyncio.gather(
        _ingest_fx(t1, date(2026, 12, 21), "84.1000000000"),
        _ingest_fx(t4, date(2026, 12, 24), "84.5000000000"),
    )

    async with factory() as s_fx_chk:
        latest_fx = (
            await s_fx_chk.execute(
                select(CurrencyExchangeRate).where(
                    CurrencyExchangeRate.base_currency == "USD",
                    CurrencyExchangeRate.quote_currency == "INR",
                    CurrencyExchangeRate.is_latest.is_(True),
                )
            )
        ).scalars().all()
        assert len(latest_fx) == 1
        assert latest_fx[0].rate_timestamp == t4
        assert latest_fx[0].rate == Decimal("84.5000000000")

    # 5. Provider last_success_at is monotonic (backfill with older fetched_at & concurrent fetched_at).
    t5 = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
    t6 = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    async with factory() as s_mono:
        async with s_mono.begin():
            await s_mono.execute(
                text("UPDATE data_providers SET last_success_at = NULL WHERE code = 'nse_bhavcopy'")
            )
            svc_m = MarketDataService(s_mono)
            await svc_m.ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_id,
                    provider_code="nse_bhavcopy",
                    price_date=date(2026, 12, 25),
                    price_timestamp=t5,
                    interval="1D",
                    price_type="EOD_CLOSE",
                    close_price="1880.00",
                    currency="INR",
                    fetched_at=t5,
                )
            )
            # Older backfill with fetched_at=t1 must NOT move last_success_at backwards.
            await svc_m.ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_id,
                    provider_code="nse_bhavcopy",
                    price_date=date(2026, 12, 19),
                    price_timestamp=datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc),
                    interval="1D",
                    price_type="EOD_CLOSE",
                    close_price="1810.00",
                    currency="INR",
                    fetched_at=t1,
                )
            )
        prov_after_backfill = (
            await s_mono.execute(select(DataProvider).where(DataProvider.code == "nse_bhavcopy"))
        ).scalar_one()
        assert prov_after_backfill.last_success_at == t5

    async def _ingest_with_fetched(ts: datetime, d: date, fetched: datetime) -> None:
        async with factory() as s_mc:
            async with s_mc.begin():
                await MarketDataService(s_mc).ingest_fx_rate(
                    req=IngestFxRateRequest(
                        base_currency="USD",
                        quote_currency="INR",
                        rate="84.6000000000",
                        rate_date=d,
                        rate_timestamp=ts,
                        rate_type="REFERENCE_EOD",
                        provider_code="nse_bhavcopy",
                        fetched_at=fetched,
                    )
                )

    await asyncio.gather(
        _ingest_with_fetched(t5, date(2026, 12, 25), t2),
        _ingest_with_fetched(t6, date(2026, 12, 26), t6),
    )

    async with factory() as s_prov_chk:
        prov_final = (
            await s_prov_chk.execute(select(DataProvider).where(DataProvider.code == "nse_bhavcopy"))
        ).scalar_one()
        assert prov_final.last_success_at == t6
