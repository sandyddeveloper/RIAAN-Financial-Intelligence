"""Repositories for rebuildable cash-balance and position-snapshot projections."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy import delete, select, update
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
