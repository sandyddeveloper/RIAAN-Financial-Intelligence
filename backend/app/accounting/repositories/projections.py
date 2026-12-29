"""Repositories for rebuildable cash-balance and position-snapshot projections."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.accounting import CashBalance, PositionSnapshot


class CashBalanceRepository:
    """Ownership-scoped repository for ``CashBalance`` projections."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get_for_update(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID,
        currency: str,
    ) -> CashBalance | None:
        stmt = (
            select(CashBalance)
            .where(
                CashBalance.user_id == user_id,
                CashBalance.portfolio_id == portfolio_id,
                CashBalance.account_id == account_id,
                CashBalance.currency == currency,
            )
            .with_for_update()
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_by_account_currency(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID,
        currency: str,
    ) -> CashBalance | None:
        stmt = select(CashBalance).where(
            CashBalance.user_id == user_id,
            CashBalance.portfolio_id == portfolio_id,
            CashBalance.account_id == account_id,
            CashBalance.currency == currency,
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def save(self, balance: CashBalance) -> CashBalance:
        self._db.add(balance)
        await self._db.flush()
        return balance

    async def list_by_portfolio(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID | None = None,
        currency: str | None = None,
    ) -> list[CashBalance]:
        stmt = select(CashBalance).where(
            CashBalance.user_id == user_id,
            CashBalance.portfolio_id == portfolio_id,
        )
        if account_id is not None:
            stmt = stmt.where(CashBalance.account_id == account_id)
        if currency is not None:
            stmt = stmt.where(CashBalance.currency == currency)
        stmt = stmt.order_by(CashBalance.account_id.asc(), CashBalance.currency.asc())
        return list((await self._db.execute(stmt)).scalars().all())


class PositionSnapshotRepository:
    """Ownership-scoped repository for ``PositionSnapshot`` projections."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get_latest_for_update(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID,
        instrument_id: UUID,
    ) -> PositionSnapshot | None:
        stmt = (
            select(PositionSnapshot)
            .where(
                PositionSnapshot.user_id == user_id,
                PositionSnapshot.portfolio_id == portfolio_id,
                PositionSnapshot.account_id == account_id,
                PositionSnapshot.instrument_id == instrument_id,
                PositionSnapshot.is_latest.is_(True),
            )
            .with_for_update()
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_by_date_for_update(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID,
        instrument_id: UUID,
        as_of_date: date,
    ) -> PositionSnapshot | None:
        stmt = (
            select(PositionSnapshot)
            .where(
                PositionSnapshot.user_id == user_id,
                PositionSnapshot.portfolio_id == portfolio_id,
                PositionSnapshot.account_id == account_id,
                PositionSnapshot.instrument_id == instrument_id,
                PositionSnapshot.as_of_date == as_of_date,
            )
            .with_for_update()
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def clear_latest_flag(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID,
        instrument_id: UUID,
    ) -> None:
        stmt = (
            update(PositionSnapshot)
            .where(
                PositionSnapshot.user_id == user_id,
                PositionSnapshot.portfolio_id == portfolio_id,
                PositionSnapshot.account_id == account_id,
                PositionSnapshot.instrument_id == instrument_id,
                PositionSnapshot.is_latest.is_(True),
            )
            .values(is_latest=False)
        )
        await self._db.execute(stmt)

    async def get_before_date(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID,
        instrument_id: UUID,
        before_date: date,
    ) -> PositionSnapshot | None:
        stmt = (
            select(PositionSnapshot)
            .where(
                PositionSnapshot.user_id == user_id,
                PositionSnapshot.portfolio_id == portfolio_id,
                PositionSnapshot.account_id == account_id,
                PositionSnapshot.instrument_id == instrument_id,
                PositionSnapshot.as_of_date < before_date,
            )
            .order_by(PositionSnapshot.as_of_date.desc())
            .limit(1)
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def delete_from_date(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID,
        instrument_id: UUID,
        from_date: date,
    ) -> None:
        stmt = delete(PositionSnapshot).where(
            PositionSnapshot.user_id == user_id,
            PositionSnapshot.portfolio_id == portfolio_id,
            PositionSnapshot.account_id == account_id,
            PositionSnapshot.instrument_id == instrument_id,
            PositionSnapshot.as_of_date >= from_date,
        )
        await self._db.execute(stmt)

    async def save(self, snapshot: PositionSnapshot) -> PositionSnapshot:
        self._db.add(snapshot)
        await self._db.flush()
        return snapshot

    async def list_current(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID | None = None,
        include_zero: bool = False,
    ) -> list[PositionSnapshot]:
        stmt = select(PositionSnapshot).where(
            PositionSnapshot.user_id == user_id,
            PositionSnapshot.portfolio_id == portfolio_id,
            PositionSnapshot.is_latest.is_(True),
        )
        if account_id is not None:
            stmt = stmt.where(PositionSnapshot.account_id == account_id)
        if not include_zero:
            stmt = stmt.where(PositionSnapshot.quantity > 0)
        stmt = stmt.order_by(PositionSnapshot.account_id.asc(), PositionSnapshot.instrument_id.asc())
        return list((await self._db.execute(stmt)).scalars().all())

    async def list_history(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID | None = None,
        instrument_id: UUID | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[PositionSnapshot], int]:
        base = select(PositionSnapshot).where(
            PositionSnapshot.user_id == user_id,
            PositionSnapshot.portfolio_id == portfolio_id,
        )
        count_stmt = select(func.count()).select_from(PositionSnapshot).where(
            PositionSnapshot.user_id == user_id,
            PositionSnapshot.portfolio_id == portfolio_id,
        )
        if account_id is not None:
            base = base.where(PositionSnapshot.account_id == account_id)
            count_stmt = count_stmt.where(PositionSnapshot.account_id == account_id)
        if instrument_id is not None:
            base = base.where(PositionSnapshot.instrument_id == instrument_id)
            count_stmt = count_stmt.where(PositionSnapshot.instrument_id == instrument_id)
        if from_date is not None:
            base = base.where(PositionSnapshot.as_of_date >= from_date)
            count_stmt = count_stmt.where(PositionSnapshot.as_of_date >= from_date)
        if to_date is not None:
            base = base.where(PositionSnapshot.as_of_date <= to_date)
            count_stmt = count_stmt.where(PositionSnapshot.as_of_date <= to_date)

        total = int((await self._db.execute(count_stmt)).scalar_one())
        stmt = (
            base.order_by(
                PositionSnapshot.as_of_date.desc(),
                PositionSnapshot.instrument_id.asc(),
                PositionSnapshot.account_id.asc(),
                PositionSnapshot.id.asc(),
            )
            .limit(limit)
            .offset(offset)
        )
        rows = list((await self._db.execute(stmt)).scalars().all())
        return rows, total
