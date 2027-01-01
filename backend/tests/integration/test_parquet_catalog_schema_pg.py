"""PostgreSQL 18 integration tests for Stage A7.1 Parquet catalog schema & pointer updates."""

from __future__ import annotations

import hashlib
import tempfile
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from app.accounting.services.parquet_store import (
    ParquetMarketDataStore,
    ParquetPriceRow,
    upsert_parquet_catalog_pointer,
)
from app.db.models.accounting import (
    AssetCategory,
    FinancialInstrument,
    MarketDataParquetCatalog,
)
from app.db.models.connections import DataProvider
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


async def test_a71_parquet_catalog_constraints_and_pointer_advancement_pg(
    db_engine: AsyncEngine,
) -> None:
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    inst_id = uuid4()
    prov_id: UUID | None = None

    async with factory() as s:
        async with s.begin():
            await s.execute(text("TRUNCATE TABLE market_data_parquet_catalog RESTART IDENTITY CASCADE"))
            prov = (
                await s.execute(select(DataProvider).where(DataProvider.code == "nse_bhavcopy"))
            ).scalar_one()
            prov_id = prov.id
            cat = (
                await s.execute(select(AssetCategory).where(AssetCategory.code == "IN_EQUITY"))
            ).scalar_one()
            s.add(
                FinancialInstrument(
                    id=inst_id,
                    category_id=cat.id,
                    canonical_symbol=f"A71_TEST_{inst_id.hex[:8]}",
                    name="A71 Parquet Test Equity",
                    exchange_code="NSE",
                    currency="INR",
                    allows_fractional=False,
                    quantity_scale=0,
                    valuation_basis="market_close",
                    allows_short=False,
                    is_active=True,
                )
            )

    assert prov_id is not None
    now_utc = datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    quote_digest = hashlib.sha256(b"a71-quote").hexdigest()

    # 1. FX catalog row with is_adjusted=True must be rejected by CHECK constraint
    async with factory() as s:
        with pytest.raises(IntegrityError):
            s.add(
                MarketDataParquetCatalog(
                    dataset_kind="FX_RATES",
                    instrument_id=None,
                    base_currency="USD",
                    quote_currency="INR",
                    provider_id=prov_id,
                    interval=None,
                    rate_type="REFERENCE_EOD",
                    is_adjusted=True,
                    partition_year=2025,
                    generation_id=uuid4(),
                    relative_path="fx/USD_INR/REFERENCE_EOD/2025/bad.parquet",
                    file_sha256="a" * 64,
                    file_size_bytes=128,
                    row_count=1,
                    min_date=date(2025, 1, 15),
                    max_date=date(2025, 1, 15),
                    min_timestamp=now_utc,
                    max_timestamp=now_utc,
                    source_snapshot_at=now_utc,
                )
            )
            await s.flush()
        await s.rollback()

    # 2. Atomic pointer advancement across two immutable generations
    with tempfile.TemporaryDirectory() as tmp_dir:
        store = ParquetMarketDataStore(tmp_dir)
        row1 = ParquetPriceRow(
            instrument_id=inst_id,
            provider_id=prov_id,
            price_date=date(2025, 1, 15),
            price_timestamp=now_utc,
            interval="1D",
            price_type="EOD_CLOSE",
            is_adjusted=False,
            open_price=None,
            high_price=None,
            low_price=None,
            close_price=Decimal("100.0000000000"),
            volume=Decimal("1000.000000"),
            currency="INR",
            checksum_sha256=quote_digest,
            fetched_at=now_utc,
        )
        art1 = store.write_price_generation(
            instrument_id=inst_id,
            provider_id=prov_id,
            interval="1D",
            is_adjusted=False,
            partition_year=2025,
            rows=[row1],
        )
        async with factory() as s:
            async with s.begin():
                cat1 = await upsert_parquet_catalog_pointer(
                    s,
                    artifact=art1,
                    provider_id=prov_id,
                    partition_year=2025,
                    source_snapshot_at=now_utc,
                    instrument_id=inst_id,
                    interval="1D",
                    is_adjusted=False,
                )
                cat1_id = cat1.id

        art2 = store.write_price_generation(
            instrument_id=inst_id,
            provider_id=prov_id,
            interval="1D",
            is_adjusted=False,
            partition_year=2025,
            rows=[row1],
        )
        async with factory() as s:
            async with s.begin():
                cat2 = await upsert_parquet_catalog_pointer(
                    s,
                    artifact=art2,
                    provider_id=prov_id,
                    partition_year=2025,
                    source_snapshot_at=now_utc,
                    instrument_id=inst_id,
                    interval="1D",
                    is_adjusted=False,
                )
                assert cat2.id == cat1_id
                assert cat2.generation_id == art2.generation_id
                assert cat2.relative_path == art2.relative_path
                assert cat2.file_sha256 == art2.file_sha256
