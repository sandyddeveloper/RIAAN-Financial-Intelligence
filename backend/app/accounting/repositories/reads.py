"""Read-only repositories for portfolio valuations, external imports, and reconciliation records."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.accounting import (
    ExternalImport,
    PortfolioValuation,
    ReconciliationRecord,
)


class ValuationReadRepository:
    """Ownership-scoped read repository for ``PortfolioValuation`` records."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get_latest(
        self, *, user_id: UUID, portfolio_id: UUID
    ) -> PortfolioValuation | None:
        stmt = (
            select(PortfolioValuation)
            .where(
                PortfolioValuation.user_id == user_id,
                PortfolioValuation.portfolio_id == portfolio_id,
            )
            .order_by(PortfolioValuation.valuation_date.desc())
            .limit(1)
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def list_by_portfolio(
        self, *, user_id: UUID, portfolio_id: UUID, limit: int = 30, offset: int = 0
    ) -> tuple[list[PortfolioValuation], int]:
        base = select(PortfolioValuation).where(
            PortfolioValuation.user_id == user_id,
            PortfolioValuation.portfolio_id == portfolio_id,
        )
        count_stmt = select(func.count()).select_from(PortfolioValuation).where(
            PortfolioValuation.user_id == user_id,
            PortfolioValuation.portfolio_id == portfolio_id,
        )
        total = int((await self._db.execute(count_stmt)).scalar_one())
        stmt = (
            base.order_by(PortfolioValuation.valuation_date.desc(), PortfolioValuation.id.asc())
            .limit(limit)
            .offset(offset)
        )
        rows = list((await self._db.execute(stmt)).scalars().all())
        return rows, total


class IngestionReadRepository:
    """Ownership-scoped read repository for ``ExternalImport`` and ``ReconciliationRecord``."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def list_imports(
        self, *, user_id: UUID, portfolio_id: UUID, limit: int = 50, offset: int = 0
    ) -> tuple[list[ExternalImport], int]:
        base = select(ExternalImport).where(
            ExternalImport.user_id == user_id,
            ExternalImport.portfolio_id == portfolio_id,
        )
        count_stmt = select(func.count()).select_from(ExternalImport).where(
            ExternalImport.user_id == user_id,
            ExternalImport.portfolio_id == portfolio_id,
        )
        total = int((await self._db.execute(count_stmt)).scalar_one())
        stmt = (
            base.order_by(ExternalImport.created_at.desc(), ExternalImport.id.asc())
            .limit(limit)
            .offset(offset)
        )
        rows = list((await self._db.execute(stmt)).scalars().all())
        return rows, total

    async def list_reconciliation_records(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ReconciliationRecord], int]:
        base = select(ReconciliationRecord).where(
            ReconciliationRecord.user_id == user_id,
            ReconciliationRecord.portfolio_id == portfolio_id,
        )
        count_stmt = select(func.count()).select_from(ReconciliationRecord).where(
            ReconciliationRecord.user_id == user_id,
            ReconciliationRecord.portfolio_id == portfolio_id,
        )
        if status is not None:
            base = base.where(ReconciliationRecord.status == status)
            count_stmt = count_stmt.where(ReconciliationRecord.status == status)
        total = int((await self._db.execute(count_stmt)).scalar_one())
        stmt = (
            base.order_by(
                ReconciliationRecord.as_of_date.desc(),
                ReconciliationRecord.created_at.desc(),
                ReconciliationRecord.id.asc(),
            )
            .limit(limit)
            .offset(offset)
        )
        rows = list((await self._db.execute(stmt)).scalars().all())
        return rows, total
