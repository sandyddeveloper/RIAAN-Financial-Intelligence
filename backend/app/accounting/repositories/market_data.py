"""Repository for market prices, FX rates, provider lookups, and latest-flag locks."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.errors import PriceTypeConflictError, QuoteTieBreakConflictError
from app.db.models.accounting import CurrencyExchangeRate, PriceHistory
from app.db.models.connections import DataProvider

_PRICE_TYPE_PRIORITY: dict[str, int] = {
    "EOD_CLOSE": 4,
    "DELAYED": 3,
    "SPOT": 2,
    "MANUAL": 1,
}
_EXCHANGE_PRICE_TYPES = frozenset({"EOD_CLOSE", "DELAYED", "SPOT"})


def _canonical_price_row_digest(row: PriceHistory) -> str:
    from app.accounting.services.market_data_providers.base import compute_quote_payload_sha256

    return compute_quote_payload_sha256(
        instrument_id=row.instrument_id,
        provider_id=row.provider_id,
        price_timestamp=row.price_timestamp,
        interval=row.interval,
        is_adjusted=row.is_adjusted,
        price_type=row.price_type,
        open_price=row.open_price,
        high_price=row.high_price,
        low_price=row.low_price,
        close_price=row.close_price,
        volume=row.volume,
        currency=row.currency,
    )


class MarketDataRepository:
    """PostgreSQL-backed repository for ``PriceHistory``, ``CurrencyExchangeRate``, and ``DataProvider``."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get_provider_by_code(self, *, code: str) -> DataProvider | None:
        stmt = select(DataProvider).where(DataProvider.code == code)
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_provider_by_id(self, *, provider_id: UUID) -> DataProvider | None:
        stmt = select(DataProvider).where(DataProvider.id == provider_id)
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def touch_provider_last_success(
        self, *, provider_id: UUID, fetched_at: datetime
    ) -> None:
        """Monotonically advance ``DataProvider.last_success_at`` without moving backwards."""
        stmt = (
            update(DataProvider)
            .where(DataProvider.id == provider_id)
            .values(
                last_success_at=func.coalesce(
                    func.greatest(DataProvider.last_success_at, fetched_at),
                    fetched_at,
                )
            )
        )
        await self._db.execute(stmt)

    async def acquire_price_latest_lock(self, *, instrument_id: UUID, is_adjusted: bool) -> None:
        """Serialize concurrent ``is_latest`` maintenance for ``(instrument_id, is_adjusted)``."""
        await self._db.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('riaan:price_latest:' || :key, 0)"
                ")"
            ),
            {"key": f"{instrument_id}:{int(is_adjusted)}"},
        )

    async def acquire_fx_latest_lock(self, *, base_currency: str, quote_currency: str) -> None:
        """Serialize concurrent ``is_latest`` maintenance for ``(base_currency, quote_currency)``."""
        await self._db.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('riaan:fx_latest:' || :key, 0)"
                ")"
            ),
            {"key": f"{base_currency}:{quote_currency}"},
        )

    async def get_price_by_unique_key(
        self,
        *,
        instrument_id: UUID,
        provider_id: UUID,
        price_timestamp: datetime,
        interval: str,
        is_adjusted: bool,
    ) -> PriceHistory | None:
        stmt = select(PriceHistory).where(
            PriceHistory.instrument_id == instrument_id,
            PriceHistory.provider_id == provider_id,
            PriceHistory.price_timestamp == price_timestamp,
            PriceHistory.interval == interval,
            PriceHistory.is_adjusted.is_(is_adjusted),
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_latest_price(
        self, *, instrument_id: UUID, is_adjusted: bool = False
    ) -> PriceHistory | None:
        stmt = (
            select(PriceHistory)
            .where(
                PriceHistory.instrument_id == instrument_id,
                PriceHistory.is_adjusted.is_(is_adjusted),
                PriceHistory.is_latest.is_(True),
            )
            .order_by(PriceHistory.price_timestamp.desc(), PriceHistory.id.desc())
            .limit(1)
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def list_price_history(
        self,
        *,
        instrument_id: UUID,
        is_adjusted: bool = False,
        start_date: date | None = None,
        end_date: date | None = None,
        limit: int = 100,
    ) -> list[PriceHistory]:
        stmt = select(PriceHistory).where(
            PriceHistory.instrument_id == instrument_id,
            PriceHistory.is_adjusted.is_(is_adjusted),
        )
        if start_date is not None:
            stmt = stmt.where(PriceHistory.price_date >= start_date)
        if end_date is not None:
            stmt = stmt.where(PriceHistory.price_date <= end_date)
        stmt = stmt.order_by(
            PriceHistory.price_date.desc(),
            PriceHistory.price_timestamp.desc(),
            PriceHistory.id.desc(),
        ).limit(limit)
        return list((await self._db.execute(stmt)).scalars().all())

    async def upsert_price(self, row: PriceHistory) -> tuple[PriceHistory, bool]:
        """Idempotently upsert a ``PriceHistory`` row and maintain ``is_latest`` atomically."""
        saved, status = await self.upsert_price_with_status(row)
        return saved, status == "inserted"

    async def upsert_price_with_status(
        self, row: PriceHistory
    ) -> tuple[PriceHistory, Literal["inserted", "updated", "skipped"]]:
        """Upsert ``PriceHistory`` enforcing price-type precedence & canonical tie-breaking."""
        await self.acquire_price_latest_lock(
            instrument_id=row.instrument_id, is_adjusted=row.is_adjusted
        )
        existing = await self.get_price_by_unique_key(
            instrument_id=row.instrument_id,
            provider_id=row.provider_id,
            price_timestamp=row.price_timestamp,
            interval=row.interval,
            is_adjusted=row.is_adjusted,
        )
        current_latest = await self.get_latest_price(
            instrument_id=row.instrument_id, is_adjusted=row.is_adjusted
        )
        should_be_latest = (
            current_latest is None
            or row.price_timestamp >= current_latest.price_timestamp
        )

        if existing is not None:
            types_pair = {existing.price_type, row.price_type}
            if "NAV" in types_pair and bool(types_pair & _EXCHANGE_PRICE_TYPES):
                raise PriceTypeConflictError(
                    f"Incompatible price_type collision: existing={existing.price_type!r}, "
                    f"incoming={row.price_type!r}."
                )

            existing_prio = _PRICE_TYPE_PRIORITY.get(existing.price_type, 0)
            incoming_prio = _PRICE_TYPE_PRIORITY.get(row.price_type, 0)

            if incoming_prio < existing_prio:
                return existing, "skipped"

            if incoming_prio == existing_prio:
                if row.fetched_at < existing.fetched_at:
                    return existing, "skipped"
                if row.fetched_at == existing.fetched_at:
                    existing_digest = _canonical_price_row_digest(existing)
                    incoming_digest = _canonical_price_row_digest(row)
                    if incoming_digest == existing_digest:
                        return existing, "skipped"
                    raise QuoteTieBreakConflictError(
                        "Equal-priority quote conflict at identical fetched_at with differing payload."
                    )

            existing.price_date = row.price_date
            existing.price_type = row.price_type
            existing.open_price = row.open_price
            existing.high_price = row.high_price
            existing.low_price = row.low_price
            existing.close_price = row.close_price
            existing.volume = row.volume
            existing.currency = row.currency
            existing.fetched_at = row.fetched_at
            existing.parquet_ref = row.parquet_ref
            existing.checksum_sha256 = row.checksum_sha256
            if should_be_latest:
                await self._db.execute(
                    update(PriceHistory)
                    .where(
                        PriceHistory.instrument_id == row.instrument_id,
                        PriceHistory.is_adjusted.is_(row.is_adjusted),
                        PriceHistory.is_latest.is_(True),
                        PriceHistory.id != existing.id,
                    )
                    .values(is_latest=False)
                )
                existing.is_latest = True
            await self._db.flush()
            return existing, "updated"

        if should_be_latest:
            await self._db.execute(
                update(PriceHistory)
                .where(
                    PriceHistory.instrument_id == row.instrument_id,
                    PriceHistory.is_adjusted.is_(row.is_adjusted),
                    PriceHistory.is_latest.is_(True),
                )
                .values(is_latest=False)
            )
            row.is_latest = True
        else:
            row.is_latest = False

        self._db.add(row)
        await self._db.flush()
        return row, "inserted"

    async def get_fx_by_unique_key(
        self,
        *,
        base_currency: str,
        quote_currency: str,
        rate_date: date,
        provider_id: UUID,
        rate_type: str,
    ) -> CurrencyExchangeRate | None:
        stmt = select(CurrencyExchangeRate).where(
            CurrencyExchangeRate.base_currency == base_currency,
            CurrencyExchangeRate.quote_currency == quote_currency,
            CurrencyExchangeRate.rate_date == rate_date,
            CurrencyExchangeRate.provider_id == provider_id,
            CurrencyExchangeRate.rate_type == rate_type,
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_latest_fx_rate(
        self, *, base_currency: str, quote_currency: str
    ) -> CurrencyExchangeRate | None:
        stmt = (
            select(CurrencyExchangeRate)
            .where(
                CurrencyExchangeRate.base_currency == base_currency,
                CurrencyExchangeRate.quote_currency == quote_currency,
                CurrencyExchangeRate.is_latest.is_(True),
            )
            .order_by(CurrencyExchangeRate.rate_timestamp.desc(), CurrencyExchangeRate.id.desc())
            .limit(1)
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def list_fx_rates(
        self,
        *,
        base_currency: str,
        quote_currency: str,
        start_date: date | None = None,
        end_date: date | None = None,
        limit: int = 100,
    ) -> list[CurrencyExchangeRate]:
        stmt = select(CurrencyExchangeRate).where(
            CurrencyExchangeRate.base_currency == base_currency,
            CurrencyExchangeRate.quote_currency == quote_currency,
        )
        if start_date is not None:
            stmt = stmt.where(CurrencyExchangeRate.rate_date >= start_date)
        if end_date is not None:
            stmt = stmt.where(CurrencyExchangeRate.rate_date <= end_date)
        stmt = stmt.order_by(
            CurrencyExchangeRate.rate_date.desc(),
            CurrencyExchangeRate.rate_timestamp.desc(),
            CurrencyExchangeRate.id.desc(),
        ).limit(limit)
        return list((await self._db.execute(stmt)).scalars().all())

    async def upsert_fx_rate(
        self, row: CurrencyExchangeRate
    ) -> tuple[CurrencyExchangeRate, bool]:
        """Idempotently upsert a ``CurrencyExchangeRate`` row and maintain ``is_latest`` atomically."""
        await self.acquire_fx_latest_lock(
            base_currency=row.base_currency, quote_currency=row.quote_currency
        )
        existing = await self.get_fx_by_unique_key(
            base_currency=row.base_currency,
            quote_currency=row.quote_currency,
            rate_date=row.rate_date,
            provider_id=row.provider_id,
            rate_type=row.rate_type,
        )
        current_latest = await self.get_latest_fx_rate(
            base_currency=row.base_currency, quote_currency=row.quote_currency
        )
        should_be_latest = (
            current_latest is None
            or row.rate_timestamp >= current_latest.rate_timestamp
        )

        if existing is not None:
            existing.rate = row.rate
            existing.rate_timestamp = row.rate_timestamp
            existing.fetched_at = row.fetched_at
            if should_be_latest:
                await self._db.execute(
                    update(CurrencyExchangeRate)
                    .where(
                        CurrencyExchangeRate.base_currency == row.base_currency,
                        CurrencyExchangeRate.quote_currency == row.quote_currency,
                        CurrencyExchangeRate.is_latest.is_(True),
                        CurrencyExchangeRate.id != existing.id,
                    )
                    .values(is_latest=False)
                )
                existing.is_latest = True
            await self._db.flush()
            return existing, False

        if should_be_latest:
            await self._db.execute(
                update(CurrencyExchangeRate)
                .where(
                    CurrencyExchangeRate.base_currency == row.base_currency,
                    CurrencyExchangeRate.quote_currency == row.quote_currency,
                    CurrencyExchangeRate.is_latest.is_(True),
                )
                .values(is_latest=False)
            )
            row.is_latest = True
        else:
            row.is_latest = False

        self._db.add(row)
        await self._db.flush()
        return row, True
