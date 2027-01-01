"""Repository queries for ownership-scoped FIFO Tax Lots, Disposals, and Rebuild Runs."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.accounting import TaxLot, TaxLotDisposal, TaxLotRebuildRun


class TaxLotReadRepository:
    """Ownership-scoped read queries over derived FIFO tax-lot tables."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get_rebuild_run(
        self, *, user_id: UUID, portfolio_id: UUID, rebuild_run_id: UUID
    ) -> TaxLotRebuildRun | None:
        stmt = select(TaxLotRebuildRun).where(
            TaxLotRebuildRun.id == rebuild_run_id,
            TaxLotRebuildRun.user_id == user_id,
            TaxLotRebuildRun.portfolio_id == portfolio_id,
            TaxLotRebuildRun.status == "COMPLETED",
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_latest_completed_run(
        self, *, user_id: UUID, portfolio_id: UUID
    ) -> TaxLotRebuildRun | None:
        stmt = (
            select(TaxLotRebuildRun)
            .where(
                TaxLotRebuildRun.user_id == user_id,
                TaxLotRebuildRun.portfolio_id == portfolio_id,
                TaxLotRebuildRun.status == "COMPLETED",
            )
            .order_by(TaxLotRebuildRun.computed_at.desc(), TaxLotRebuildRun.id.desc())
            .limit(1)
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def list_rebuild_runs(
        self, *, user_id: UUID, portfolio_id: UUID, limit: int, offset: int
    ) -> tuple[list[TaxLotRebuildRun], int]:
        base = select(TaxLotRebuildRun).where(
            TaxLotRebuildRun.user_id == user_id,
            TaxLotRebuildRun.portfolio_id == portfolio_id,
        )
        total = int(
            (await self._db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
        )
        rows = list(
            (
                await self._db.execute(
                    base.order_by(
                        TaxLotRebuildRun.computed_at.desc(), TaxLotRebuildRun.id.desc()
                    )
                    .limit(limit)
                    .offset(offset)
                )
            )
            .scalars()
            .all()
        )
        return rows, total

    async def list_tax_lots(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        rebuild_run_id: UUID,
        account_id: UUID | None = None,
        instrument_id: UUID | None = None,
        include_closed: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[TaxLot], int]:
        base = select(TaxLot).where(
            TaxLot.user_id == user_id,
            TaxLot.portfolio_id == portfolio_id,
            TaxLot.rebuild_run_id == rebuild_run_id,
        )
        if account_id is not None:
            base = base.where(TaxLot.account_id == account_id)
        if instrument_id is not None:
            base = base.where(TaxLot.instrument_id == instrument_id)
        if not include_closed:
            base = base.where(TaxLot.is_closed.is_(False))

        total = int(
            (await self._db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
        )
        rows = list(
            (
                await self._db.execute(
                    base.order_by(TaxLot.acquired_date.asc(), TaxLot.id.asc())
                    .limit(limit)
                    .offset(offset)
                )
            )
            .scalars()
            .all()
        )
        return rows, total

    async def list_disposals(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        rebuild_run_id: UUID,
        instrument_id: UUID | None = None,
        term_classification: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[TaxLotDisposal], int]:
        base = select(TaxLotDisposal).where(
            TaxLotDisposal.user_id == user_id,
            TaxLotDisposal.portfolio_id == portfolio_id,
            TaxLotDisposal.rebuild_run_id == rebuild_run_id,
        )
        if instrument_id is not None:
            base = base.join(
                TaxLot,
                (TaxLotDisposal.tax_lot_id == TaxLot.id)
                & (TaxLot.user_id == user_id)
                & (TaxLot.portfolio_id == portfolio_id),
            ).where(TaxLot.instrument_id == instrument_id)
        if term_classification is not None:
            base = base.where(TaxLotDisposal.term_classification == term_classification)
        if from_date is not None:
            base = base.where(TaxLotDisposal.disposed_date >= from_date)
        if to_date is not None:
            base = base.where(TaxLotDisposal.disposed_date <= to_date)

        total = int(
            (await self._db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
        )
        rows = list(
            (
                await self._db.execute(
                    base.order_by(TaxLotDisposal.disposed_date.asc(), TaxLotDisposal.id.asc())
                    .limit(limit)
                    .offset(offset)
                )
            )
            .scalars()
            .all()
        )
        return rows, total

    async def list_all_disposals_for_summary(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        rebuild_run_id: UUID,
        from_date: date | None = None,
        to_date: date | None = None,
    ) -> list[TaxLotDisposal]:
        stmt = select(TaxLotDisposal).where(
            TaxLotDisposal.user_id == user_id,
            TaxLotDisposal.portfolio_id == portfolio_id,
            TaxLotDisposal.rebuild_run_id == rebuild_run_id,
        )
        if from_date is not None:
            stmt = stmt.where(TaxLotDisposal.disposed_date >= from_date)
        if to_date is not None:
            stmt = stmt.where(TaxLotDisposal.disposed_date <= to_date)
        return list((await self._db.execute(stmt)).scalars().all())

    async def list_open_lots_for_summary(
        self, *, user_id: UUID, portfolio_id: UUID, rebuild_run_id: UUID
    ) -> list[TaxLot]:
        stmt = select(TaxLot).where(
            TaxLot.user_id == user_id,
            TaxLot.portfolio_id == portfolio_id,
            TaxLot.rebuild_run_id == rebuild_run_id,
            TaxLot.is_closed.is_(False),
        )
        return list((await self._db.execute(stmt)).scalars().all())
