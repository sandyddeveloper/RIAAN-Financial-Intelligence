"""Stage A7.2 Parquet export orchestration, verified reads, integrity audit, and safe GC."""

from __future__ import annotations

from datetime import date
from uuid import UUID

import pyarrow as pa
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.errors import (
    InvalidFinancialValueError,
    ParquetIdentityMismatchError,
    ParquetIntegrityError,
    ParquetRowCountMismatchError,
)
from app.accounting.repositories.containers import InstrumentRepository
from app.accounting.repositories.market_data import (
    MarketDataRepository,
    _canonical_price_row_digest,
)
from app.accounting.schemas.market_data import (
    ParquetCatalogEntryOutput,
    ParquetExportOutput,
    ParquetFxRowOutput,
    ParquetPriceRowOutput,
    ParquetVerifyItemOutput,
    ParquetVerifySummaryOutput,
)
from app.accounting.services.parquet_store import (
    ParquetFxRow,
    ParquetMarketDataStore,
    ParquetPriceRow,
    upsert_parquet_catalog_pointer,
)
from app.config.settings import Settings
from app.core.audit import append_audit_event
from app.core.exceptions import NotFoundError
from app.db.models.accounting import CurrencyExchangeRate, MarketDataParquetCatalog, PriceHistory

_GC_LOCK_KEY = "riaan:parquet_gc"


def _to_catalog_output(row: MarketDataParquetCatalog) -> ParquetCatalogEntryOutput:
    return ParquetCatalogEntryOutput(
        id=row.id,
        dataset_kind=row.dataset_kind,  # type: ignore[arg-type]
        instrument_id=row.instrument_id,
        base_currency=row.base_currency,
        quote_currency=row.quote_currency,
        provider_id=row.provider_id,
        interval=row.interval,
        rate_type=row.rate_type,
        is_adjusted=row.is_adjusted,
        partition_year=row.partition_year,
        generation_id=row.generation_id,
        relative_path=row.relative_path,
        file_sha256=row.file_sha256,
        file_size_bytes=row.file_size_bytes,
        row_count=row.row_count,
        min_date=row.min_date,
        max_date=row.max_date,
        min_timestamp=row.min_timestamp,
        max_timestamp=row.max_timestamp,
        schema_version=row.schema_version,
        source_snapshot_at=row.source_snapshot_at,
    )


class ParquetExportService:
    """Orchestrates MVCC-consistent Parquet exports, verified paginated reads, and GC."""

    def __init__(self, db: AsyncSession, *, settings: Settings) -> None:
        self._db = db
        self._settings = settings
        self._inst_repo = InstrumentRepository(db)
        self._md_repo = MarketDataRepository(db)
        self._store = ParquetMarketDataStore(
            settings.parquet_dir,
            compression=settings.parquet_compression,
            max_export_rows=settings.max_parquet_export_rows,
            max_file_bytes=settings.max_parquet_file_bytes,
        )

    async def _acquire_shared_gc_lock(self) -> None:
        await self._db.execute(
            text(
                "SELECT pg_advisory_xact_lock_shared("
                "hashtextextended(:key, 0)"
                ")"
            ),
            {"key": _GC_LOCK_KEY},
        )

    async def _acquire_exclusive_gc_lock(self) -> None:
        await self._db.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended(:key, 0)"
                ")"
            ),
            {"key": _GC_LOCK_KEY},
        )

    async def _acquire_partition_export_lock(self, *, partition_key: str) -> None:
        await self._db.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('riaan:parquet_export:' || :key, 0)"
                ")"
            ),
            {"key": partition_key},
        )

    async def export_price_partition(
        self,
        *,
        user_id: UUID,
        instrument_id: UUID,
        provider_code: str,
        interval: str,
        is_adjusted: bool,
        partition_year: int,
    ) -> ParquetExportOutput:
        inst = await self._inst_repo.get_by_id(instrument_id=instrument_id)
        if inst is None:
            raise NotFoundError(f"Instrument {instrument_id} not found.")
        provider = await self._md_repo.get_provider_by_code(code=provider_code.strip())
        if provider is None:
            raise NotFoundError(f"DataProvider {provider_code!r} not found.")

        await self._acquire_shared_gc_lock()
        await self._acquire_partition_export_lock(
            partition_key=f"PRICES:{inst.id}:{provider.id}:{interval}:{int(is_adjusted)}:{partition_year}"
        )

        y_start = date(partition_year, 1, 1)
        y_end = date(partition_year, 12, 31)
        stmt = (
            select(PriceHistory, func.statement_timestamp())
            .where(
                PriceHistory.instrument_id == inst.id,
                PriceHistory.provider_id == provider.id,
                PriceHistory.interval == interval,
                PriceHistory.is_adjusted.is_(is_adjusted),
                PriceHistory.price_date >= y_start,
                PriceHistory.price_date <= y_end,
            )
            .order_by(
                PriceHistory.price_date.asc(),
                PriceHistory.price_timestamp.asc(),
                PriceHistory.id.asc(),
            )
            .limit(self._settings.max_parquet_export_rows + 1)
        )
        result_rows = (await self._db.execute(stmt)).all()
        if len(result_rows) > self._settings.max_parquet_export_rows:
            raise InvalidFinancialValueError(
                f"Price partition exceeds max_parquet_export_rows ({self._settings.max_parquet_export_rows})."
            )
        if not result_rows:
            return ParquetExportOutput(status="EMPTY_NO_OP", row_count=0, catalog_entry=None)

        source_snapshot_at = result_rows[0][1]
        p_rows: list[ParquetPriceRow] = []
        for idx, (row, _) in enumerate(result_rows):
            p_rows.append(
                ParquetPriceRow(
                    instrument_id=row.instrument_id,
                    provider_id=row.provider_id,
                    price_date=row.price_date,
                    price_timestamp=row.price_timestamp,
                    interval=row.interval,
                    price_type=row.price_type,
                    is_adjusted=row.is_adjusted,
                    open_price=row.open_price,
                    high_price=row.high_price,
                    low_price=row.low_price,
                    close_price=row.close_price,
                    volume=row.volume,
                    currency=row.currency,
                    checksum_sha256=row.checksum_sha256 or _canonical_price_row_digest(row),
                    fetched_at=row.fetched_at,
                    row_id=idx,
                )
            )

        existing = (
            await self._db.execute(
                select(MarketDataParquetCatalog).where(
                    MarketDataParquetCatalog.dataset_kind == "PRICES",
                    MarketDataParquetCatalog.instrument_id == inst.id,
                    MarketDataParquetCatalog.provider_id == provider.id,
                    MarketDataParquetCatalog.interval == interval,
                    MarketDataParquetCatalog.is_adjusted.is_(is_adjusted),
                    MarketDataParquetCatalog.partition_year == partition_year,
                )
            )
        ).scalar_one_or_none()

        artifact = self._store.write_price_generation(
            instrument_id=inst.id,
            provider_id=provider.id,
            interval=interval,
            is_adjusted=is_adjusted,
            partition_year=partition_year,
            rows=p_rows,
        )

        if (
            existing is not None
            and existing.file_sha256 == artifact.file_sha256
            and existing.row_count == artifact.row_count
        ):
            self._store._resolve_safe_relative_path(artifact.relative_path).unlink(
                missing_ok=True
            )
            export_status = "UNCHANGED"
            saved_cat = existing
        else:
            export_status = "UPDATED" if existing is not None else "CREATED"
            saved_cat = await upsert_parquet_catalog_pointer(
                self._db,
                artifact=artifact,
                provider_id=provider.id,
                partition_year=partition_year,
                source_snapshot_at=source_snapshot_at,
                instrument_id=inst.id,
                interval=interval,
                is_adjusted=is_adjusted,
            )

        await append_audit_event(
            self._db,
            event_type="parquet_partition_exported",
            actor_type="user",
            actor_id=user_id,
            resource_type="market_data_parquet_catalog",
            resource_id=str(saved_cat.id),
            action_metadata={
                "dataset_kind": "PRICES",
                "instrument_id": str(inst.id),
                "provider_code": provider.code,
                "interval": interval,
                "is_adjusted": is_adjusted,
                "partition_year": partition_year,
                "generation_id": str(saved_cat.generation_id),
                "file_sha256": saved_cat.file_sha256,
                "row_count": saved_cat.row_count,
                "status": export_status,
            },
        )
        await self._db.flush()
        return ParquetExportOutput(
            status=export_status,  # type: ignore[arg-type]
            row_count=saved_cat.row_count,
            catalog_entry=_to_catalog_output(saved_cat),
        )

    async def export_fx_partition(
        self,
        *,
        user_id: UUID,
        base_currency: str,
        quote_currency: str,
        provider_code: str,
        rate_type: str,
        partition_year: int,
    ) -> ParquetExportOutput:
        base_u = base_currency.strip().upper()
        quote_u = quote_currency.strip().upper()
        if base_u == quote_u:
            raise InvalidFinancialValueError("base_currency and quote_currency must differ.")
        provider = await self._md_repo.get_provider_by_code(code=provider_code.strip())
        if provider is None:
            raise NotFoundError(f"DataProvider {provider_code!r} not found.")

        await self._acquire_shared_gc_lock()
        await self._acquire_partition_export_lock(
            partition_key=f"FX:{base_u}:{quote_u}:{provider.id}:{rate_type}:{partition_year}"
        )

        y_start = date(partition_year, 1, 1)
        y_end = date(partition_year, 12, 31)
        stmt = (
            select(CurrencyExchangeRate, func.statement_timestamp())
            .where(
                CurrencyExchangeRate.base_currency == base_u,
                CurrencyExchangeRate.quote_currency == quote_u,
                CurrencyExchangeRate.provider_id == provider.id,
                CurrencyExchangeRate.rate_type == rate_type,
                CurrencyExchangeRate.rate_date >= y_start,
                CurrencyExchangeRate.rate_date <= y_end,
            )
            .order_by(
                CurrencyExchangeRate.rate_date.asc(),
                CurrencyExchangeRate.rate_timestamp.asc(),
                CurrencyExchangeRate.id.asc(),
            )
            .limit(self._settings.max_parquet_export_rows + 1)
        )
        result_rows = (await self._db.execute(stmt)).all()
        if len(result_rows) > self._settings.max_parquet_export_rows:
            raise InvalidFinancialValueError(
                f"FX partition exceeds max_parquet_export_rows ({self._settings.max_parquet_export_rows})."
            )
        if not result_rows:
            return ParquetExportOutput(status="EMPTY_NO_OP", row_count=0, catalog_entry=None)

        source_snapshot_at = result_rows[0][1]
        fx_rows = [
            ParquetFxRow(
                base_currency=row.base_currency,
                quote_currency=row.quote_currency,
                rate_date=row.rate_date,
                rate_timestamp=row.rate_timestamp,
                provider_id=row.provider_id,
                rate_type=row.rate_type,
                rate=row.rate,
                fetched_at=row.fetched_at,
                row_id=idx,
            )
            for idx, (row, _) in enumerate(result_rows)
        ]

        existing = (
            await self._db.execute(
                select(MarketDataParquetCatalog).where(
                    MarketDataParquetCatalog.dataset_kind == "FX_RATES",
                    MarketDataParquetCatalog.base_currency == base_u,
                    MarketDataParquetCatalog.quote_currency == quote_u,
                    MarketDataParquetCatalog.provider_id == provider.id,
                    MarketDataParquetCatalog.rate_type == rate_type,
                    MarketDataParquetCatalog.partition_year == partition_year,
                )
            )
        ).scalar_one_or_none()

        artifact = self._store.write_fx_generation(
            base_currency=base_u,
            quote_currency=quote_u,
            provider_id=provider.id,
            rate_type=rate_type,
            partition_year=partition_year,
            rows=fx_rows,
        )

        if (
            existing is not None
            and existing.file_sha256 == artifact.file_sha256
            and existing.row_count == artifact.row_count
        ):
            self._store._resolve_safe_relative_path(artifact.relative_path).unlink(
                missing_ok=True
            )
            export_status = "UNCHANGED"
            saved_cat = existing
        else:
            export_status = "UPDATED" if existing is not None else "CREATED"
            saved_cat = await upsert_parquet_catalog_pointer(
                self._db,
                artifact=artifact,
                provider_id=provider.id,
                partition_year=partition_year,
                source_snapshot_at=source_snapshot_at,
                base_currency=base_u,
                quote_currency=quote_u,
                rate_type=rate_type,
            )

        await append_audit_event(
            self._db,
            event_type="parquet_partition_exported",
            actor_type="user",
            actor_id=user_id,
            resource_type="market_data_parquet_catalog",
            resource_id=str(saved_cat.id),
            action_metadata={
                "dataset_kind": "FX_RATES",
                "base_currency": base_u,
                "quote_currency": quote_u,
                "provider_code": provider.code,
                "rate_type": rate_type,
                "partition_year": partition_year,
                "generation_id": str(saved_cat.generation_id),
                "file_sha256": saved_cat.file_sha256,
                "row_count": saved_cat.row_count,
                "status": export_status,
            },
        )
        await self._db.flush()
        return ParquetExportOutput(
            status=export_status,  # type: ignore[arg-type]
            row_count=saved_cat.row_count,
            catalog_entry=_to_catalog_output(saved_cat),
        )

    async def list_catalog(
        self,
        *,
        dataset_kind: str | None = None,
        instrument_id: UUID | None = None,
        base_currency: str | None = None,
        quote_currency: str | None = None,
        provider_id: UUID | None = None,
        is_adjusted: bool | None = None,
        partition_year: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ParquetCatalogEntryOutput], int]:
        filters = []
        if dataset_kind is not None:
            filters.append(MarketDataParquetCatalog.dataset_kind == dataset_kind)
        if instrument_id is not None:
            filters.append(MarketDataParquetCatalog.instrument_id == instrument_id)
        if base_currency is not None:
            filters.append(MarketDataParquetCatalog.base_currency == base_currency.upper())
        if quote_currency is not None:
            filters.append(MarketDataParquetCatalog.quote_currency == quote_currency.upper())
        if provider_id is not None:
            filters.append(MarketDataParquetCatalog.provider_id == provider_id)
        if is_adjusted is not None:
            filters.append(MarketDataParquetCatalog.is_adjusted.is_(is_adjusted))
        if partition_year is not None:
            filters.append(MarketDataParquetCatalog.partition_year == partition_year)

        total = (
            await self._db.execute(
                select(func.count(MarketDataParquetCatalog.id)).where(*filters)
            )
        ).scalar_one()
        rows = (
            (
                await self._db.execute(
                    select(MarketDataParquetCatalog)
                    .where(*filters)
                    .order_by(
                        MarketDataParquetCatalog.dataset_kind.asc(),
                        MarketDataParquetCatalog.partition_year.desc(),
                        MarketDataParquetCatalog.id.asc(),
                    )
                    .limit(limit)
                    .offset(offset)
                )
            )
            .scalars()
            .all()
        )
        return [_to_catalog_output(r) for r in rows], int(total)

    def _validate_price_catalog_identity(
        self, cat: MarketDataParquetCatalog, rows: list[ParquetPriceRow]
    ) -> None:
        if len(rows) != cat.row_count:
            raise ParquetRowCountMismatchError(
                f"Parquet row count {len(rows)} does not match catalog row_count {cat.row_count}."
            )
        for r in rows:
            if (
                r.instrument_id != cat.instrument_id
                or r.provider_id != cat.provider_id
                or r.interval != cat.interval
                or r.is_adjusted != cat.is_adjusted
                or r.price_date.year != cat.partition_year
            ):
                raise ParquetIdentityMismatchError(
                    "Decoded Parquet price row does not match catalog partition identity."
                )

    def _validate_fx_catalog_identity(
        self, cat: MarketDataParquetCatalog, rows: list[ParquetFxRow]
    ) -> None:
        if len(rows) != cat.row_count:
            raise ParquetRowCountMismatchError(
                f"Parquet row count {len(rows)} does not match catalog row_count {cat.row_count}."
            )
        for r in rows:
            if (
                r.base_currency != cat.base_currency
                or r.quote_currency != cat.quote_currency
                or r.provider_id != cat.provider_id
                or r.rate_type != cat.rate_type
                or r.rate_date.year != cat.partition_year
            ):
                raise ParquetIdentityMismatchError(
                    "Decoded Parquet FX row does not match catalog partition identity."
                )

    async def read_price_partition(
        self,
        *,
        instrument_id: UUID,
        provider_id: UUID,
        interval: str,
        is_adjusted: bool,
        partition_year: int,
        start_date: date | None = None,
        end_date: date | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[ParquetPriceRowOutput], int]:
        if start_date is not None and end_date is not None and start_date > end_date:
            raise InvalidFinancialValueError("start_date cannot be after end_date.")
        cat = (
            await self._db.execute(
                select(MarketDataParquetCatalog).where(
                    MarketDataParquetCatalog.dataset_kind == "PRICES",
                    MarketDataParquetCatalog.instrument_id == instrument_id,
                    MarketDataParquetCatalog.provider_id == provider_id,
                    MarketDataParquetCatalog.interval == interval,
                    MarketDataParquetCatalog.is_adjusted.is_(is_adjusted),
                    MarketDataParquetCatalog.partition_year == partition_year,
                )
            )
        ).scalar_one_or_none()
        if cat is None:
            raise NotFoundError("Requested PRICES Parquet partition is not cataloged.")

        rows = self._store.read_price_generation(
            relative_path=cat.relative_path, expected_sha256=cat.file_sha256
        )
        self._validate_price_catalog_identity(cat, rows)
        filtered = [
            r
            for r in rows
            if (start_date is None or r.price_date >= start_date)
            and (end_date is None or r.price_date <= end_date)
        ]
        total = len(filtered)
        page = filtered[offset : offset + limit]
        return (
            [
                ParquetPriceRowOutput(
                    instrument_id=r.instrument_id,
                    provider_id=r.provider_id,
                    price_date=r.price_date,
                    price_timestamp=r.price_timestamp,
                    interval=r.interval,
                    price_type=r.price_type,
                    is_adjusted=r.is_adjusted,
                    open_price=str(r.open_price) if r.open_price is not None else None,
                    high_price=str(r.high_price) if r.high_price is not None else None,
                    low_price=str(r.low_price) if r.low_price is not None else None,
                    close_price=str(r.close_price),
                    volume=str(r.volume) if r.volume is not None else None,
                    currency=r.currency,
                    checksum_sha256=r.checksum_sha256,
                    fetched_at=r.fetched_at,
                )
                for r in page
            ],
            total,
        )

    async def read_fx_partition(
        self,
        *,
        base_currency: str,
        quote_currency: str,
        provider_id: UUID,
        rate_type: str,
        partition_year: int,
        start_date: date | None = None,
        end_date: date | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[ParquetFxRowOutput], int]:
        if start_date is not None and end_date is not None and start_date > end_date:
            raise InvalidFinancialValueError("start_date cannot be after end_date.")
        base_u, quote_u = base_currency.strip().upper(), quote_currency.strip().upper()
        cat = (
            await self._db.execute(
                select(MarketDataParquetCatalog).where(
                    MarketDataParquetCatalog.dataset_kind == "FX_RATES",
                    MarketDataParquetCatalog.base_currency == base_u,
                    MarketDataParquetCatalog.quote_currency == quote_u,
                    MarketDataParquetCatalog.provider_id == provider_id,
                    MarketDataParquetCatalog.rate_type == rate_type,
                    MarketDataParquetCatalog.partition_year == partition_year,
                )
            )
        ).scalar_one_or_none()
        if cat is None:
            raise NotFoundError("Requested FX_RATES Parquet partition is not cataloged.")

        rows = self._store.read_fx_generation(
            relative_path=cat.relative_path, expected_sha256=cat.file_sha256
        )
        self._validate_fx_catalog_identity(cat, rows)
        filtered = [
            r
            for r in rows
            if (start_date is None or r.rate_date >= start_date)
            and (end_date is None or r.rate_date <= end_date)
        ]
        total = len(filtered)
        page = filtered[offset : offset + limit]
        return (
            [
                ParquetFxRowOutput(
                    base_currency=r.base_currency,
                    quote_currency=r.quote_currency,
                    rate_date=r.rate_date,
                    rate_timestamp=r.rate_timestamp,
                    provider_id=r.provider_id,
                    rate_type=r.rate_type,
                    rate=str(r.rate),
                    fetched_at=r.fetched_at,
                )
                for r in page
            ],
            total,
        )

    async def verify_catalog_integrity(
        self, *, user_id: UUID, dataset_kind: str | None = None
    ) -> ParquetVerifySummaryOutput:
        """Read-only integrity verification across cataloged Parquet generations."""
        stmt = select(MarketDataParquetCatalog).order_by(MarketDataParquetCatalog.id.asc())
        if dataset_kind is not None:
            stmt = stmt.where(MarketDataParquetCatalog.dataset_kind == dataset_kind)
        cats = list((await self._db.execute(stmt)).scalars().all())

        items: list[ParquetVerifyItemOutput] = []
        ok_count = 0
        failed_count = 0
        for cat in cats:
            status_str = "OK"
            detail: str | None = None
            try:
                if cat.dataset_kind == "PRICES":
                    p_rows = self._store.read_price_generation(
                        relative_path=cat.relative_path, expected_sha256=cat.file_sha256
                    )
                    self._validate_price_catalog_identity(cat, p_rows)
                else:
                    f_rows = self._store.read_fx_generation(
                        relative_path=cat.relative_path, expected_sha256=cat.file_sha256
                    )
                    self._validate_fx_catalog_identity(cat, f_rows)
                ok_count += 1
            except ParquetIntegrityError as exc:
                status_str = exc.integrity_status
                detail = exc.message
                failed_count += 1
            except (OSError, InvalidFinancialValueError, pa.ArrowException, ValueError) as exc:
                status_str = "IO_ERROR"
                detail = str(exc)
                failed_count += 1

            items.append(
                ParquetVerifyItemOutput(
                    catalog_id=cat.id,
                    dataset_kind=cat.dataset_kind,
                    partition_year=cat.partition_year,
                    generation_id=cat.generation_id,
                    relative_path=cat.relative_path,
                    status=status_str,  # type: ignore[arg-type]
                    detail=detail,
                )
            )

        await append_audit_event(
            self._db,
            event_type="parquet_catalog_verified",
            actor_type="user",
            actor_id=user_id,
            resource_type="market_data_parquet_catalog",
            resource_id="all",
            action_metadata={
                "dataset_kind": dataset_kind or "ALL",
                "checked_count": len(items),
                "ok_count": ok_count,
                "failed_count": failed_count,
            },
        )
        await self._db.flush()
        return ParquetVerifySummaryOutput(
            checked_count=len(items),
            ok_count=ok_count,
            failed_count=failed_count,
            items=items,
        )

    async def cleanup_orphans(
        self,
        *,
        user_id: UUID,
        stale_tmp_max_age_seconds: int = 3600,
        stale_gen_min_age_seconds: int = 3600,
    ) -> int:
        """Acquire exclusive GC lock, read catalog references, and reclaim unreferenced files."""
        await self._acquire_exclusive_gc_lock()
        referenced = set(
            (
                await self._db.execute(select(MarketDataParquetCatalog.relative_path))
            )
            .scalars()
            .all()
        )
        removed = self._store.cleanup_orphan_generations(
            referenced_relative_paths=referenced,
            stale_tmp_max_age_seconds=stale_tmp_max_age_seconds,
            stale_gen_min_age_seconds=stale_gen_min_age_seconds,
        )
        await append_audit_event(
            self._db,
            event_type="parquet_orphans_cleaned",
            actor_type="user",
            actor_id=user_id,
            resource_type="market_data_parquet_catalog",
            resource_id="gc",
            action_metadata={"removed_files": removed},
        )
        await self._db.flush()
        return removed
