"""Repositories for immutable ledger transactions, entries, fees, and corporate actions."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.accounting import (
    CorporateAction,
    CorporateActionApplication,
    Transaction,
    TransactionEntry,
    TransactionFee,
)


class TransactionRepository:
    """Ownership-scoped repository for append-only ledger records."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get_by_id(
        self,
        *,
        user_id: UUID,
        transaction_id: UUID,
        portfolio_id: UUID | None = None,
    ) -> Transaction | None:
        stmt = select(Transaction).where(
            Transaction.id == transaction_id,
            Transaction.user_id == user_id,
        )
        if portfolio_id is not None:
            stmt = stmt.where(Transaction.portfolio_id == portfolio_id)
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_by_dedup_hash(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID,
        dedup_hash: str,
    ) -> Transaction | None:
        stmt = select(Transaction).where(
            Transaction.user_id == user_id,
            Transaction.portfolio_id == portfolio_id,
            Transaction.account_id == account_id,
            Transaction.dedup_hash == dedup_hash,
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def list_instrument_activity_from_date(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID,
        instrument_id: UUID,
        from_date: date,
    ) -> list[Transaction]:
        """Return all transactions touching ``instrument_id`` on or after ``from_date`` in deterministic order."""
        txn_ids_stmt = (
            select(TransactionEntry.transaction_id)
            .where(TransactionEntry.instrument_id == instrument_id)
            .distinct()
        )
        stmt = (
            select(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.portfolio_id == portfolio_id,
                Transaction.account_id == account_id,
                Transaction.trade_date >= from_date,
                Transaction.id.in_(txn_ids_stmt),
            )
            .order_by(Transaction.trade_date.asc(), Transaction.sequence_no.asc())
        )
        return list((await self._db.execute(stmt)).scalars().all())

    async def get_reversal_for(
        self, *, user_id: UUID, portfolio_id: UUID, reverses_txn_id: UUID
    ) -> Transaction | None:
        stmt = select(Transaction).where(
            Transaction.user_id == user_id,
            Transaction.portfolio_id == portfolio_id,
            Transaction.reverses_txn_id == reverses_txn_id,
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def list_entries(self, *, transaction_id: UUID) -> list[TransactionEntry]:
        stmt = (
            select(TransactionEntry)
            .where(TransactionEntry.transaction_id == transaction_id)
            .order_by(TransactionEntry.line_no.asc())
        )
        return list((await self._db.execute(stmt)).scalars().all())

    async def list_fees(self, *, transaction_id: UUID) -> list[TransactionFee]:
        stmt = (
            select(TransactionFee)
            .where(TransactionFee.transaction_id == transaction_id)
            .order_by(TransactionFee.created_at.asc(), TransactionFee.id.asc())
        )
        return list((await self._db.execute(stmt)).scalars().all())

    async def list_transactions(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID | None = None,
        txn_type: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Transaction], int]:
        base = select(Transaction).where(
            Transaction.user_id == user_id,
            Transaction.portfolio_id == portfolio_id,
        )
        count_stmt = select(func.count()).select_from(Transaction).where(
            Transaction.user_id == user_id,
            Transaction.portfolio_id == portfolio_id,
        )
        if account_id is not None:
            base = base.where(Transaction.account_id == account_id)
            count_stmt = count_stmt.where(Transaction.account_id == account_id)
        if txn_type is not None:
            base = base.where(Transaction.txn_type == txn_type)
            count_stmt = count_stmt.where(Transaction.txn_type == txn_type)
        if from_date is not None:
            base = base.where(Transaction.trade_date >= from_date)
            count_stmt = count_stmt.where(Transaction.trade_date >= from_date)
        if to_date is not None:
            base = base.where(Transaction.trade_date <= to_date)
            count_stmt = count_stmt.where(Transaction.trade_date <= to_date)

        total = int((await self._db.execute(count_stmt)).scalar_one())
        stmt = (
            base.order_by(Transaction.trade_date.desc(), Transaction.sequence_no.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = list((await self._db.execute(stmt)).scalars().all())
        return rows, total

    async def next_sequence_no(self, *, portfolio_id: UUID, trade_date: date) -> int:
        stmt = select(func.coalesce(func.max(Transaction.sequence_no), 0)).where(
            Transaction.portfolio_id == portfolio_id,
            Transaction.trade_date == trade_date,
        )
        current_max = int((await self._db.execute(stmt)).scalar_one())
        return current_max + 1

    async def insert_transaction_graph(
        self,
        *,
        transaction: Transaction,
        entries: list[TransactionEntry],
        fees: list[TransactionFee],
    ) -> Transaction:
        """Stage a complete transaction, its entries, and its fees in the current DB transaction."""
        self._db.add(transaction)
        for entry in entries:
            self._db.add(entry)
        for fee in fees:
            self._db.add(fee)
        await self._db.flush()
        return transaction


class CorporateActionRepository:
    """Controlled access for global ``CorporateAction`` events and per-account applications."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get_for_share(self, *, corporate_action_id: UUID) -> CorporateAction | None:
        stmt = (
            select(CorporateAction)
            .where(CorporateAction.id == corporate_action_id)
            .with_for_update(read=True)
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_application_by_id(
        self, *, user_id: UUID, application_id: UUID
    ) -> CorporateActionApplication | None:
        stmt = select(CorporateActionApplication).where(
            CorporateActionApplication.id == application_id,
            CorporateActionApplication.user_id == user_id,
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()
