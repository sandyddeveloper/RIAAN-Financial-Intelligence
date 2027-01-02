"""Stage A7.2 PostgreSQL 18 integration, concurrency, RBAC, and integrity audit tests."""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from app.accounting.errors import (
    ParquetChecksumMismatchError,
    ParquetIdentityMismatchError,
    ParquetMissingFileError,
    ParquetRowCountMismatchError,
)
from app.accounting.services.parquet_export_service import ParquetExportService
from app.accounting.services.parquet_store import ParquetMarketDataStore
from app.core.security import create_access_token
from app.db.models.accounting import (
    AssetCategory,
    CurrencyExchangeRate,
    FinancialInstrument,
    MarketDataParquetCatalog,
    Portfolio,
    PortfolioValuation,
    PriceHistory,
    TaxLot,
    TaxLotDisposal,
    Transaction,
    TransactionEntry,
)
from app.db.models.connections import DataProvider
from app.db.models.user import AuthSession, User
from app.db.session import get_db_session
from app.main import create_app
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import TEST_JWT_SECRET, make_test_settings

pytestmark = [pytest.mark.integration]

_PROTECTED_TABLES = (
    ("transactions", Transaction),
    ("transaction_entries", TransactionEntry),
    ("tax_lots", TaxLot),
    ("tax_lot_disposals", TaxLotDisposal),
    ("portfolio_valuations", PortfolioValuation),
    ("price_history", PriceHistory),
    ("currency_exchange_rates", CurrencyExchangeRate),
)


async def _reset_all_tables(db_engine: AsyncEngine) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE "
                "market_data_parquet_catalog, "
                "portfolio_valuations, "
                "tax_lot_disposals, tax_lots, "
                "transaction_entries, transactions, "
                "price_history, currency_exchange_rates, "
                "financial_instruments, accounts, portfolios, "
                "audit_events, auth_sessions, broker_connections, "
                "user_settings, users "
                "RESTART IDENTITY CASCADE"
            )
        )


def _serialize_row(row: Any) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for col in row.__table__.columns:
        val = getattr(row, col.name)
        if isinstance(val, Decimal):
            data[col.name] = str(val)
        elif isinstance(val, (datetime, date, uuid.UUID)):
            data[col.name] = val.isoformat() if isinstance(val, (datetime, date)) else str(val)
        else:
            data[col.name] = val
    return data


async def _snapshot_protected_tables(session: AsyncSession) -> dict[str, list[dict[str, Any]]]:
    snap: dict[str, list[dict[str, Any]]] = {}
    for name, model in _PROTECTED_TABLES:
        rows = (await session.execute(select(model).order_by(model.id))).scalars().all()
        snap[name] = [_serialize_row(r) for r in rows]
    return snap


@asynccontextmanager
async def _test_client(db_engine: AsyncEngine, settings: Any) -> AsyncIterator[AsyncClient]:
    app = create_app(settings)
    factory = async_sessionmaker(
        bind=db_engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    async def _override_db() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db_session] = _override_db
    from app.db import session as db_session_mod

    db_session_mod._engine = db_engine
    db_session_mod._session_factory = factory
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            yield client
    finally:
        app.dependency_overrides.clear()


async def _seed_stage72_context(
    db_engine: AsyncEngine,
) -> dict[str, Any]:
    await _reset_all_tables(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as session:
        owner = User(
            id=uuid.uuid4(),
            email="owner72@example.com",
            display_name="Owner 72",
            password_hash="not-used-in-jwt-tests",
            role="owner",
            is_active=True,
        )
        viewer = User(
            id=uuid.uuid4(),
            email="viewer72@example.com",
            display_name="Viewer 72",
            password_hash="not-used-in-jwt-tests",
            role="viewer",
            is_active=True,
        )
        session.add_all([owner, viewer])
        await session.flush()

        now = datetime.now(UTC)
        owner_sess = AuthSession(
            id=uuid.uuid4(),
            user_id=owner.id,
            refresh_token_hash="hash-owner-72",
            expires_at=now.replace(year=now.year + 1),
        )
        viewer_sess = AuthSession(
            id=uuid.uuid4(),
            user_id=viewer.id,
            refresh_token_hash="hash-viewer-72",
            expires_at=now.replace(year=now.year + 1),
        )
        session.add_all([owner_sess, viewer_sess])

        portfolio = Portfolio(
            id=uuid.uuid4(),
            user_id=owner.id,
            name="A72 Main Portfolio",
            base_currency="INR",
        )
        session.add(portfolio)

        equity_cat = (
            await session.execute(select(AssetCategory).where(AssetCategory.code == "IN_EQUITY"))
        ).scalar_one()
        nse_provider = (
            await session.execute(select(DataProvider).where(DataProvider.code == "nse_bhavcopy"))
        ).scalar_one()
        rbi_provider = (
            await session.execute(select(DataProvider).where(DataProvider.code == "rbi_dbie"))
        ).scalar_one()

        inst_infy = FinancialInstrument(
            id=uuid.uuid4(),
            category_id=equity_cat.id,
            name="Infosys Limited",
            canonical_symbol="INFY",
            exchange_code="NSE",
            currency="INR",
            quantity_scale=0,
            allows_fractional=False,
            valuation_basis="market_close",
            allows_short=False,
            is_active=True,
        )
        inst_tcs = FinancialInstrument(
            id=uuid.uuid4(),
            category_id=equity_cat.id,
            name="Tata Consultancy Services",
            canonical_symbol="TCS",
            exchange_code="NSE",
            currency="INR",
            quantity_scale=0,
            allows_fractional=False,
            valuation_basis="market_close",
            allows_short=False,
            is_active=True,
        )
        session.add_all([inst_infy, inst_tcs])
        await session.flush()

        # Seed raw + adjusted PriceHistory rows in 2025 for INFY
        ts1 = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        ts2 = datetime(2025, 1, 16, 10, 0, 0, tzinfo=UTC)
        ts3 = datetime(2025, 1, 17, 10, 0, 0, tzinfo=UTC)

        raw_rows = [
            (ts1, Decimal("1850.1234567890"), Decimal("1865.0000000000"), Decimal("1840.5000000000"), Decimal("1860.9876543210"), Decimal("1234567.654321")),
            (ts2, Decimal("1861.0000000000"), Decimal("1875.2500000000"), Decimal("1855.0000000000"), Decimal("1870.1111111111"), Decimal("987654.123456")),
            (ts3, Decimal("1870.5000000000"), Decimal("1890.0000000000"), Decimal("1868.0000000000"), Decimal("1885.5555555555"), Decimal("555555.000000")),
        ]
        for ts, o, h, lo, c, v in raw_rows:
            digest = hashlib.sha256(f"raw|{ts.isoformat()}|{c}".encode()).hexdigest()
            session.add(
                PriceHistory(
                    instrument_id=inst_infy.id,
                    provider_id=nse_provider.id,
                    price_timestamp=ts,
                    price_date=ts.date(),
                    interval="1D",
                    price_type="EOD_CLOSE",
                    open_price=o,
                    high_price=h,
                    low_price=lo,
                    close_price=c,
                    volume=v,
                    currency="INR",
                    is_adjusted=False,
                    fetched_at=ts,
                    checksum_sha256=digest,
                )
            )

        # Adjusted row for INFY
        adj_digest = hashlib.sha256(f"adj|{ts1.isoformat()}|930.4938271605".encode()).hexdigest()
        session.add(
            PriceHistory(
                instrument_id=inst_infy.id,
                provider_id=nse_provider.id,
                price_timestamp=ts1,
                price_date=ts1.date(),
                interval="1D",
                price_type="EOD_CLOSE",
                open_price=Decimal("925.0617283945"),
                high_price=Decimal("932.5000000000"),
                low_price=Decimal("920.2500000000"),
                close_price=Decimal("930.4938271605"),
                volume=Decimal("2469135.308642"),
                currency="INR",
                is_adjusted=True,
                fetched_at=ts1,
                checksum_sha256=adj_digest,
            )
        )

        # Seed FX rates USD/INR in 2025
        fx1_ts = datetime(2025, 1, 15, 7, 30, 0, tzinfo=UTC)
        fx2_ts = datetime(2025, 1, 16, 7, 30, 0, tzinfo=UTC)
        session.add_all(
            [
                CurrencyExchangeRate(
                    base_currency="USD",
                    quote_currency="INR",
                    rate_date=date(2025, 1, 15),
                    rate_timestamp=fx1_ts,
                    rate=Decimal("86.1234567890"),
                    provider_id=rbi_provider.id,
                    rate_type="REFERENCE_EOD",
                    fetched_at=fx1_ts,
                ),
                CurrencyExchangeRate(
                    base_currency="USD",
                    quote_currency="INR",
                    rate_date=date(2025, 1, 16),
                    rate_timestamp=fx2_ts,
                    rate=Decimal("86.5432109876"),
                    provider_id=rbi_provider.id,
                    rate_type="REFERENCE_EOD",
                    fetched_at=fx2_ts,
                ),
            ]
        )

        await session.commit()

        owner_tok, _ = create_access_token(
            user_id=owner.id,
            session_id=owner_sess.id,
            role="owner",
            secret_key=TEST_JWT_SECRET,
        )
        viewer_tok, _ = create_access_token(
            user_id=viewer.id,
            session_id=viewer_sess.id,
            role="viewer",
            secret_key=TEST_JWT_SECRET,
        )

        return {
            "owner_id": owner.id,
            "viewer_id": viewer.id,
            "owner_token": owner_tok,
            "viewer_token": viewer_tok,
            "inst_infy_id": inst_infy.id,
            "inst_tcs_id": inst_tcs.id,
            "nse_provider_id": nse_provider.id,
            "rbi_provider_id": rbi_provider.id,
        }


async def test_a72_export_read_pagination_precision_and_validation_pg(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    ctx = await _seed_stage72_context(db_engine)
    parquet_dir = tmp_path / "parquet_archive"
    settings = make_test_settings(
        parquet_dir=str(parquet_dir),
        database_url=str(db_engine.url.render_as_string(hide_password=False)),
    )
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        baseline = await _snapshot_protected_tables(s)

    owner_headers = {"Authorization": f"Bearer {ctx['owner_token']}"}
    viewer_headers = {"Authorization": f"Bearer {ctx['viewer_token']}"}

    async with _test_client(db_engine, settings) as client:
        # 1. Export raw prices (3 rows)
        r_raw = await client.post(
            "/api/v1/market-data/parquet/export",
            headers=owner_headers,
            json={
                "dataset_kind": "PRICES",
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_code": "nse_bhavcopy",
                "interval": "1D",
                "is_adjusted": False,
                "partition_year": 2025,
            },
        )
        assert r_raw.status_code == 200, r_raw.text
        d_raw = r_raw.json()["data"]
        assert d_raw["status"] == "CREATED"
        assert d_raw["row_count"] == 3
        assert d_raw["catalog_entry"]["generation_id"] is not None
        assert str(parquet_dir) not in r_raw.text

        # 2. Export adjusted prices (1 row)
        r_adj = await client.post(
            "/api/v1/market-data/parquet/export",
            headers=owner_headers,
            json={
                "dataset_kind": "PRICES",
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_code": "nse_bhavcopy",
                "interval": "1D",
                "is_adjusted": True,
                "partition_year": 2025,
            },
        )
        assert r_adj.status_code == 200, r_adj.text
        assert r_adj.json()["data"]["status"] == "CREATED"
        assert r_adj.json()["data"]["row_count"] == 1

        # 3. Export FX rates (2 rows)
        r_fx = await client.post(
            "/api/v1/market-data/parquet/export",
            headers=owner_headers,
            json={
                "dataset_kind": "FX_RATES",
                "base_currency": "USD",
                "quote_currency": "INR",
                "provider_code": "rbi_dbie",
                "rate_type": "REFERENCE_EOD",
                "partition_year": 2025,
            },
        )
        assert r_fx.status_code == 200, r_fx.text
        assert r_fx.json()["data"]["status"] == "CREATED"
        assert r_fx.json()["data"]["row_count"] == 2

        # 4. Catalog listing (viewer allowed)
        r_cat = await client.get("/api/v1/market-data/parquet/catalog", headers=viewer_headers)
        assert r_cat.status_code == 200
        cat_items = r_cat.json()["data"]
        assert r_cat.json()["pagination"]["total"] == 3
        assert len(cat_items) == 3
        assert str(parquet_dir) not in r_cat.text
        for item in cat_items:
            assert not os.path.isabs(item["relative_path"])

        # 5. Mandatory is_adjusted on /prices
        r_missing_adj = await client.get(
            "/api/v1/market-data/parquet/prices",
            headers=viewer_headers,
            params={
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_id": str(ctx["nse_provider_id"]),
                "interval": "1D",
                "partition_year": 2025,
            },
        )
        assert r_missing_adj.status_code == 422

        # 6. Invalid date range -> 422 on /prices and /fx-rates
        r_bad_dates_p = await client.get(
            "/api/v1/market-data/parquet/prices",
            headers=viewer_headers,
            params={
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_id": str(ctx["nse_provider_id"]),
                "interval": "1D",
                "is_adjusted": "false",
                "partition_year": 2025,
                "start_date": "2025-01-20",
                "end_date": "2025-01-10",
            },
        )
        assert r_bad_dates_p.status_code == 422

        r_bad_dates_fx = await client.get(
            "/api/v1/market-data/parquet/fx-rates",
            headers=viewer_headers,
            params={
                "base_currency": "USD",
                "quote_currency": "INR",
                "provider_id": str(ctx["rbi_provider_id"]),
                "rate_type": "REFERENCE_EOD",
                "partition_year": 2025,
                "start_date": "2025-01-20",
                "end_date": "2025-01-10",
            },
        )
        assert r_bad_dates_fx.status_code == 422

        # 7. Bounded pagination + exact Decimal precision + checksum preservation
        r_p1 = await client.get(
            "/api/v1/market-data/parquet/prices",
            headers=viewer_headers,
            params={
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_id": str(ctx["nse_provider_id"]),
                "interval": "1D",
                "is_adjusted": "false",
                "partition_year": 2025,
                "limit": 2,
                "offset": 0,
            },
        )
        assert r_p1.status_code == 200
        p1_items = r_p1.json()["data"]
        assert r_p1.json()["pagination"]["total"] == 3
        assert len(p1_items) == 2
        assert p1_items[0]["open_price"] == "1850.1234567890"
        assert p1_items[0]["close_price"] == "1860.9876543210"
        assert p1_items[0]["volume"] == "1234567.654321"
        assert p1_items[0]["checksum_sha256"] is not None

        r_p2 = await client.get(
            "/api/v1/market-data/parquet/prices",
            headers=viewer_headers,
            params={
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_id": str(ctx["nse_provider_id"]),
                "interval": "1D",
                "is_adjusted": "false",
                "partition_year": 2025,
                "limit": 2,
                "offset": 2,
            },
        )
        assert r_p2.status_code == 200
        assert len(r_p2.json()["data"]) == 1
        assert r_p2.json()["data"][0]["close_price"] == "1885.5555555555"

        # 8. Adjusted partition has only 1 row
        r_adj_read = await client.get(
            "/api/v1/market-data/parquet/prices",
            headers=viewer_headers,
            params={
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_id": str(ctx["nse_provider_id"]),
                "interval": "1D",
                "is_adjusted": "true",
                "partition_year": 2025,
            },
        )
        assert r_adj_read.status_code == 200
        assert r_adj_read.json()["pagination"]["total"] == 1
        assert r_adj_read.json()["data"][0]["close_price"] == "930.4938271605"

        # 9. FX read exact Decimal(20,10)
        r_fx_read = await client.get(
            "/api/v1/market-data/parquet/fx-rates",
            headers=viewer_headers,
            params={
                "base_currency": "USD",
                "quote_currency": "INR",
                "provider_id": str(ctx["rbi_provider_id"]),
                "rate_type": "REFERENCE_EOD",
                "partition_year": 2025,
            },
        )
        assert r_fx_read.status_code == 200
        fx_items = r_fx_read.json()["data"]
        assert r_fx_read.json()["pagination"]["total"] == 2
        assert fx_items[0]["rate"] == "86.1234567890"
        assert fx_items[1]["rate"] == "86.5432109876"

    async with factory() as s:
        after = await _snapshot_protected_tables(s)
        assert after == baseline


async def test_a72_idempotency_empty_noop_update_and_orphan_cleanup_pg(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    ctx = await _seed_stage72_context(db_engine)
    parquet_dir = tmp_path / "parquet_archive"
    settings = make_test_settings(
        parquet_dir=str(parquet_dir),
        database_url=str(db_engine.url.render_as_string(hide_password=False)),
    )
    owner_headers = {"Authorization": f"Bearer {ctx['owner_token']}"}
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with _test_client(db_engine, settings) as client:
        # 1. Empty partition -> EMPTY_NO_OP, no catalog entry
        r_empty = await client.post(
            "/api/v1/market-data/parquet/export",
            headers=owner_headers,
            json={
                "dataset_kind": "PRICES",
                "instrument_id": str(ctx["inst_tcs_id"]),
                "provider_code": "nse_bhavcopy",
                "interval": "1D",
                "is_adjusted": False,
                "partition_year": 2025,
            },
        )
        assert r_empty.status_code == 200
        assert r_empty.json()["data"]["status"] == "EMPTY_NO_OP"
        assert r_empty.json()["data"]["row_count"] == 0

        # 2. First export for INFY -> CREATED (gen 1)
        r_c1 = await client.post(
            "/api/v1/market-data/parquet/export",
            headers=owner_headers,
            json={
                "dataset_kind": "PRICES",
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_code": "nse_bhavcopy",
                "interval": "1D",
                "is_adjusted": False,
                "partition_year": 2025,
            },
        )
        assert r_c1.status_code == 200
        c1 = r_c1.json()["data"]
        assert c1["status"] == "CREATED"
        gen1_id = c1["catalog_entry"]["generation_id"]
        gen1_rel = c1["catalog_entry"]["relative_path"]
        gen1_path = parquet_dir / gen1_rel
        assert gen1_path.exists()

        # 3. Repeat export without DB change -> UNCHANGED (still gen 1)
        r_same = await client.post(
            "/api/v1/market-data/parquet/export",
            headers=owner_headers,
            json={
                "dataset_kind": "PRICES",
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_code": "nse_bhavcopy",
                "interval": "1D",
                "is_adjusted": False,
                "partition_year": 2025,
            },
        )
        assert r_same.status_code == 200
        assert r_same.json()["data"]["status"] == "UNCHANGED"
        assert r_same.json()["data"]["catalog_entry"]["generation_id"] == gen1_id
        assert r_same.json()["data"]["catalog_entry"]["relative_path"] == gen1_rel

        # 4. Insert a new PriceHistory row, re-export -> UPDATED (gen 2)
        ts4 = datetime(2025, 1, 20, 10, 0, 0, tzinfo=UTC)
        async with factory() as s:
            s.add(
                PriceHistory(
                    instrument_id=ctx["inst_infy_id"],
                    provider_id=ctx["nse_provider_id"],
                    price_timestamp=ts4,
                    price_date=ts4.date(),
                    interval="1D",
                    price_type="EOD_CLOSE",
                    close_price=Decimal("1900.0000000000"),
                    currency="INR",
                    is_adjusted=False,
                    fetched_at=ts4,
                )
            )
            await s.commit()

        r_upd = await client.post(
            "/api/v1/market-data/parquet/export",
            headers=owner_headers,
            json={
                "dataset_kind": "PRICES",
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_code": "nse_bhavcopy",
                "interval": "1D",
                "is_adjusted": False,
                "partition_year": 2025,
            },
        )
        assert r_upd.status_code == 200
        upd = r_upd.json()["data"]
        assert upd["status"] == "UPDATED"
        assert upd["catalog_entry"]["generation_id"] != gen1_id
        assert upd["row_count"] == 4
        gen2_path = parquet_dir / upd["catalog_entry"]["relative_path"]
        assert gen2_path.exists()
        assert gen1_path.exists()

        # 5. Cleanup before age threshold -> 0 removed (gen 1 is fresh)
        r_clean_fresh = await client.post(
            "/api/v1/market-data/parquet/cleanup-orphans",
            headers=owner_headers,
        )
        assert r_clean_fresh.status_code == 200
        assert r_clean_fresh.json()["data"]["removed_files"] == 0
        assert gen1_path.exists()

        # 6. Age gen 1 mtime by 2 hours, cleanup -> gen 1 removed, gen 2 preserved
        old_time = time.time() - 7200
        os.utime(gen1_path, (old_time, old_time))

        r_clean_old = await client.post(
            "/api/v1/market-data/parquet/cleanup-orphans",
            headers=owner_headers,
        )
        assert r_clean_old.status_code == 200
        assert r_clean_old.json()["data"]["removed_files"] == 1
        assert not gen1_path.exists()
        assert gen2_path.exists()


async def test_a72_verify_integrity_and_fail_closed_reads_pg(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    ctx = await _seed_stage72_context(db_engine)
    parquet_dir = tmp_path / "parquet_archive"
    settings = make_test_settings(
        parquet_dir=str(parquet_dir),
        database_url=str(db_engine.url.render_as_string(hide_password=False)),
    )
    owner_headers = {"Authorization": f"Bearer {ctx['owner_token']}"}
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with _test_client(db_engine, settings) as client:
        r_exp = await client.post(
            "/api/v1/market-data/parquet/export",
            headers=owner_headers,
            json={
                "dataset_kind": "PRICES",
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_code": "nse_bhavcopy",
                "interval": "1D",
                "is_adjusted": False,
                "partition_year": 2025,
            },
        )
        assert r_exp.status_code == 200
        rel_path = r_exp.json()["data"]["catalog_entry"]["relative_path"]
        target_file = parquet_dir / rel_path

        # 1. Verify OK
        r_v_ok = await client.post("/api/v1/market-data/parquet/verify", headers=owner_headers)
        assert r_v_ok.status_code == 200
        v_ok = r_v_ok.json()["data"]
        assert v_ok["checked_count"] == 1
        assert v_ok["ok_count"] == 1
        assert v_ok["failed_count"] == 0
        assert v_ok["items"][0]["status"] == "OK"

        # 2. ROW_COUNT_MISMATCH (catalog row_count altered)
        async with factory() as s:
            entry = (await s.execute(select(MarketDataParquetCatalog))).scalar_one()
            orig_row_count = entry.row_count
            entry.row_count = 999
            await s.commit()

        r_v_rc = await client.post("/api/v1/market-data/parquet/verify", headers=owner_headers)
        assert r_v_rc.status_code == 200
        v_rc = r_v_rc.json()["data"]
        assert v_rc["failed_count"] == 1
        assert v_rc["items"][0]["status"] == "ROW_COUNT_MISMATCH"
        assert str(parquet_dir) not in r_v_rc.text

        async with factory() as s:
            svc = ParquetExportService(s, settings=settings)
            with pytest.raises(ParquetRowCountMismatchError):
                await svc.read_price_partition(
                    instrument_id=ctx["inst_infy_id"],
                    provider_id=ctx["nse_provider_id"],
                    interval="1D",
                    is_adjusted=False,
                    partition_year=2025,
                )

        # Restore row_count
        async with factory() as s:
            entry = (await s.execute(select(MarketDataParquetCatalog))).scalar_one()
            entry.row_count = orig_row_count
            await s.commit()

        # 3. IDENTITY_MISMATCH (catalog says is_adjusted=False, file has is_adjusted=True)
        orig_bytes = target_file.read_bytes()
        table = pq.read_table(target_file)
        bad_adj = pa.array([True] * table.num_rows, type=pa.bool_())
        idx = table.schema.get_field_index("is_adjusted")
        modified_table = table.set_column(idx, table.schema.field(idx), bad_adj)
        pq.write_table(modified_table, target_file, compression="zstd")
        import hashlib

        mod_bytes = target_file.read_bytes()
        mod_sha = hashlib.sha256(mod_bytes).hexdigest()
        async with factory() as s:
            entry = (await s.execute(select(MarketDataParquetCatalog))).scalar_one()
            orig_sha = entry.file_sha256
            orig_size = entry.file_size_bytes
            entry.file_sha256 = mod_sha
            entry.file_size_bytes = len(mod_bytes)
            await s.commit()

        r_v_id = await client.post("/api/v1/market-data/parquet/verify", headers=owner_headers)
        assert r_v_id.status_code == 200
        assert r_v_id.json()["data"]["items"][0]["status"] == "IDENTITY_MISMATCH"

        async with factory() as s:
            svc = ParquetExportService(s, settings=settings)
            with pytest.raises(ParquetIdentityMismatchError):
                await svc.read_price_partition(
                    instrument_id=ctx["inst_infy_id"],
                    provider_id=ctx["nse_provider_id"],
                    interval="1D",
                    is_adjusted=False,
                    partition_year=2025,
                )

        # Restore original file & catalog metadata
        target_file.write_bytes(orig_bytes)
        async with factory() as s:
            entry = (await s.execute(select(MarketDataParquetCatalog))).scalar_one()
            entry.file_sha256 = orig_sha
            entry.file_size_bytes = orig_size
            await s.commit()

        # 4. CHECKSUM_MISMATCH (file corrupted)
        target_file.write_bytes(b"corrupted-parquet-bytes")
        r_v_cs = await client.post("/api/v1/market-data/parquet/verify", headers=owner_headers)
        assert r_v_cs.status_code == 200
        assert r_v_cs.json()["data"]["items"][0]["status"] == "CHECKSUM_MISMATCH"
        # Verify did not mutate catalog entry
        async with factory() as s:
            entry = (await s.execute(select(MarketDataParquetCatalog))).scalar_one()
            assert entry.file_sha256 == orig_sha
            svc = ParquetExportService(s, settings=settings)
            with pytest.raises(ParquetChecksumMismatchError):
                await svc.read_price_partition(
                    instrument_id=ctx["inst_infy_id"],
                    provider_id=ctx["nse_provider_id"],
                    interval="1D",
                    is_adjusted=False,
                    partition_year=2025,
                )

        # 4b. IO_ERROR on malformed Parquet bytes with matching catalog checksum
        malformed_bytes = b"NOT_A_VALID_PARQUET_FILE"
        malformed_sha = hashlib.sha256(malformed_bytes).hexdigest()
        target_file.write_bytes(malformed_bytes)
        async with factory() as s:
            entry = (await s.execute(select(MarketDataParquetCatalog))).scalar_one()
            entry.file_sha256 = malformed_sha
            entry.file_size_bytes = len(malformed_bytes)
            await s.commit()

        r_v_mal = await client.post("/api/v1/market-data/parquet/verify", headers=owner_headers)
        assert r_v_mal.status_code == 200, r_v_mal.text
        v_mal = r_v_mal.json()["data"]
        assert v_mal["failed_count"] == 1
        assert v_mal["items"][0]["status"] == "IO_ERROR"
        assert str(parquet_dir) not in r_v_mal.text

        # Confirm verify remained read-only and read endpoint fails closed (422, not 500)
        async with factory() as s:
            entry = (await s.execute(select(MarketDataParquetCatalog))).scalar_one()
            assert entry.file_sha256 == malformed_sha
            assert entry.file_size_bytes == len(malformed_bytes)

        r_read_mal = await client.get(
            "/api/v1/market-data/parquet/prices",
            headers=owner_headers,
            params={
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_id": str(ctx["nse_provider_id"]),
                "interval": "1D",
                "is_adjusted": "false",
                "partition_year": 2025,
            },
        )
        assert r_read_mal.status_code == 422

        # 4c. IO_ERROR on malformed UUID in Parquet row data with matching catalog checksum
        bad_uuid_col = pa.array(["not-a-valid-uuid"] * table.num_rows, type=pa.string())
        inst_idx = table.schema.get_field_index("instrument_id")
        bad_uuid_table = table.set_column(inst_idx, table.schema.field(inst_idx), bad_uuid_col)
        pq.write_table(bad_uuid_table, target_file, compression="zstd")
        bad_uuid_bytes = target_file.read_bytes()
        bad_uuid_sha = hashlib.sha256(bad_uuid_bytes).hexdigest()
        async with factory() as s:
            entry = (await s.execute(select(MarketDataParquetCatalog))).scalar_one()
            entry.file_sha256 = bad_uuid_sha
            entry.file_size_bytes = len(bad_uuid_bytes)
            await s.commit()

        r_v_uuid = await client.post("/api/v1/market-data/parquet/verify", headers=owner_headers)
        assert r_v_uuid.status_code == 200, r_v_uuid.text
        v_uuid = r_v_uuid.json()["data"]
        assert v_uuid["failed_count"] == 1
        assert v_uuid["items"][0]["status"] == "IO_ERROR"
        async with factory() as s:
            entry = (await s.execute(select(MarketDataParquetCatalog))).scalar_one()
            assert entry.file_sha256 == bad_uuid_sha
            assert entry.file_size_bytes == len(bad_uuid_bytes)

        # 5. MISSING_FILE (file unlinked)
        target_file.unlink()
        r_v_miss = await client.post("/api/v1/market-data/parquet/verify", headers=owner_headers)
        assert r_v_miss.status_code == 200
        assert r_v_miss.json()["data"]["items"][0]["status"] == "MISSING_FILE"

        async with factory() as s:
            svc = ParquetExportService(s, settings=settings)
            with pytest.raises(ParquetMissingFileError):
                await svc.read_price_partition(
                    instrument_id=ctx["inst_infy_id"],
                    provider_id=ctx["nse_provider_id"],
                    interval="1D",
                    is_adjusted=False,
                    partition_year=2025,
                )


async def test_a72_concurrency_export_vs_cleanup_gc_lock_pg(
    db_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove cleanup_orphans blocks on riaan:parquet_gc and never deletes an in-flight generation."""
    ctx = await _seed_stage72_context(db_engine)
    parquet_dir = tmp_path / "parquet_archive"
    settings = make_test_settings(
        parquet_dir=str(parquet_dir),
        database_url=str(db_engine.url.render_as_string(hide_password=False)),
    )
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    wrote_file = asyncio.Event()
    allow_commit = asyncio.Event()
    cleanup_finished = asyncio.Event()

    orig_write = ParquetMarketDataStore.write_price_generation

    def paused_write(self: ParquetMarketDataStore, **kwargs: Any) -> Any:
        result = orig_write(self, **kwargs)
        wrote_file.set()
        return result

    monkeypatch.setattr(ParquetMarketDataStore, "write_price_generation", paused_write)

    # Pause right after write_price_generation by hooking upsert_parquet_catalog_pointer
    from app.accounting.services import parquet_export_service as export_mod

    orig_catalog_upsert = export_mod.upsert_parquet_catalog_pointer

    async def paused_catalog_upsert(*args: Any, **kwargs: Any) -> Any:
        await allow_commit.wait()
        return await orig_catalog_upsert(*args, **kwargs)

    monkeypatch.setattr(export_mod, "upsert_parquet_catalog_pointer", paused_catalog_upsert)

    async def run_export() -> Any:
        async with factory() as s:
            svc = ParquetExportService(s, settings=settings)
            res = await svc.export_price_partition(
                user_id=ctx["owner_id"],
                instrument_id=ctx["inst_infy_id"],
                provider_code="nse_bhavcopy",
                interval="1D",
                is_adjusted=False,
                partition_year=2025,
            )
            await s.commit()
            return res

    async def run_cleanup() -> int:
        await wrote_file.wait()
        async with factory() as s:
            svc = ParquetExportService(s, settings=settings)
            removed = await svc.cleanup_orphans(
                user_id=ctx["owner_id"],
                stale_tmp_max_age_seconds=3600,
                stale_gen_min_age_seconds=0,
            )
            await s.commit()
            cleanup_finished.set()
            return removed

    export_task = asyncio.create_task(run_export())
    cleanup_task = asyncio.create_task(run_cleanup())

    await wrote_file.wait()
    # Give cleanup task a moment to attempt acquiring the exclusive GC lock; it must block!
    await asyncio.sleep(0.15)
    assert not cleanup_finished.is_set()

    # Now let export commit its catalog pointer and release the shared GC lock
    allow_commit.set()
    export_res, removed_count = await asyncio.gather(export_task, cleanup_task)

    assert export_res.status == "CREATED"
    assert removed_count == 0
    assert export_res.catalog_entry is not None
    assert (parquet_dir / export_res.catalog_entry.relative_path).exists()


async def test_a72_concurrent_same_partition_exports_pg(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    ctx = await _seed_stage72_context(db_engine)
    parquet_dir = tmp_path / "parquet_archive"
    settings = make_test_settings(
        parquet_dir=str(parquet_dir),
        database_url=str(db_engine.url.render_as_string(hide_password=False)),
    )
    owner_headers = {"Authorization": f"Bearer {ctx['owner_token']}"}
    payload = {
        "dataset_kind": "PRICES",
        "instrument_id": str(ctx["inst_infy_id"]),
        "provider_code": "nse_bhavcopy",
        "interval": "1D",
        "is_adjusted": False,
        "partition_year": 2025,
    }

    async with _test_client(db_engine, settings) as client:
        r1, r2 = await asyncio.gather(
            client.post("/api/v1/market-data/parquet/export", headers=owner_headers, json=payload),
            client.post("/api/v1/market-data/parquet/export", headers=owner_headers, json=payload),
        )
        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text
        statuses = {r1.json()["data"]["status"], r2.json()["data"]["status"]}
        assert statuses == {"CREATED", "UNCHANGED"}


async def test_a72_rbac_and_no_host_path_leakage_pg(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    ctx = await _seed_stage72_context(db_engine)
    parquet_dir = tmp_path / "secret_host_parquet_root"
    settings = make_test_settings(
        parquet_dir=str(parquet_dir),
        database_url=str(db_engine.url.render_as_string(hide_password=False)),
    )
    owner_headers = {"Authorization": f"Bearer {ctx['owner_token']}"}
    viewer_headers = {"Authorization": f"Bearer {ctx['viewer_token']}"}
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with _test_client(db_engine, settings) as client:
        # Unauthenticated -> 401
        assert (await client.get("/api/v1/market-data/parquet/catalog")).status_code == 401
        assert (await client.post("/api/v1/market-data/parquet/verify")).status_code == 401
        assert (await client.post("/api/v1/market-data/parquet/cleanup-orphans")).status_code == 401
        assert (
            await client.post(
                "/api/v1/market-data/parquet/export",
                json={
                    "dataset_kind": "PRICES",
                    "instrument_id": str(ctx["inst_infy_id"]),
                    "provider_code": "nse_bhavcopy",
                    "interval": "1D",
                    "is_adjusted": False,
                    "partition_year": 2025,
                },
            )
        ).status_code == 401

        # Viewer forbidden on mutating/admin endpoints -> 403
        assert (
            await client.post(
                "/api/v1/market-data/parquet/export",
                headers=viewer_headers,
                json={
                    "dataset_kind": "PRICES",
                    "instrument_id": str(ctx["inst_infy_id"]),
                    "provider_code": "nse_bhavcopy",
                    "interval": "1D",
                    "is_adjusted": False,
                    "partition_year": 2025,
                },
            )
        ).status_code == 403
        assert (
            await client.post("/api/v1/market-data/parquet/verify", headers=viewer_headers)
        ).status_code == 403
        assert (
            await client.post("/api/v1/market-data/parquet/cleanup-orphans", headers=viewer_headers)
        ).status_code == 403

        # Owner exports, then viewer reads
        r_exp = await client.post(
            "/api/v1/market-data/parquet/export",
            headers=owner_headers,
            json={
                "dataset_kind": "PRICES",
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_code": "nse_bhavcopy",
                "interval": "1D",
                "is_adjusted": False,
                "partition_year": 2025,
            },
        )
        assert r_exp.status_code == 200
        assert (await client.get("/api/v1/market-data/parquet/catalog", headers=viewer_headers)).status_code == 200

        # Trigger verify and cleanup to generate AuditEvents
        assert (await client.post("/api/v1/market-data/parquet/verify", headers=owner_headers)).status_code == 200
        assert (
            await client.post("/api/v1/market-data/parquet/cleanup-orphans", headers=owner_headers)
        ).status_code == 200

    # Ensure zero host parquet_dir leakage in AuditEvents
    async with factory() as s:
        rows = (await s.execute(text("SELECT event_type, row_to_json(audit_events)::text FROM audit_events"))).all()
        assert len(rows) >= 3
        for event_type, serialized in rows:
            assert "secret_host_parquet_root" not in serialized, f"Host path leaked in {event_type}"
            assert str(parquet_dir) not in serialized, f"Host path leaked in {event_type}"
