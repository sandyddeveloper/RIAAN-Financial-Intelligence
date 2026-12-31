"""Repositories for immutable ledger transactions, entries, fees, and corporate actions."""

from __future__ import annotations

import hashlib
from datetime import date, timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.db.models.accounting import (
    CorporateAction,
    CorporateActionApplication,
    CurrencyExchangeRate,
    DividendRecord,
    InstrumentIdentifier,
    ReconciliationRecord,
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

    async def list_instrument_activity_before_date(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID,
        instrument_id: UUID,
        before_date: date,
    ) -> list[Transaction]:
        """Return all transactions touching ``instrument_id`` strictly before ``before_date``."""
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
                Transaction.trade_date < before_date,
                Transaction.id.in_(txn_ids_stmt),
            )
            .order_by(Transaction.trade_date.asc(), Transaction.sequence_no.asc())
        )
        return list((await self._db.execute(stmt)).scalars().all())

    async def find_external_ca_matches(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID,
        instrument_id: UUID,
        txn_types: tuple[str, ...],
        ex_date: date,
        window_days: int = 3,
    ) -> list[Transaction]:
        """Find non-corporate-action transactions matching type & date window for dedup."""
        start_d = ex_date - timedelta(days=window_days)
        end_d = ex_date + timedelta(days=window_days)
        reversed_ids_stmt = (
            select(Transaction.reverses_txn_id)
            .where(
                Transaction.portfolio_id == portfolio_id,
                Transaction.reverses_txn_id.is_not(None),
            )
        )
        stmt = (
            select(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.portfolio_id == portfolio_id,
                Transaction.account_id == account_id,
                Transaction.txn_type.in_(txn_types),
                Transaction.is_reversal.is_(False),
                Transaction.source_type.notin_(("corporate_action", "system_reversal")),
                Transaction.trade_date >= start_d,
                Transaction.trade_date <= end_d,
                Transaction.id.notin_(reversed_ids_stmt),
            )
            .order_by(Transaction.trade_date.asc(), Transaction.sequence_no.asc())
        )
        candidates = list((await self._db.execute(stmt)).scalars().all())
        if not candidates:
            return []
        # Require instrument-linked entries to match instrument_id (never match instrument-less txns).
        matched: list[Transaction] = []
        for cand in candidates:
            entries = await self.list_entries(transaction_id=cand.id)
            inst_ids = {e.instrument_id for e in entries if e.instrument_id is not None}
            if instrument_id in inst_ids:
                matched.append(cand)
        return matched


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

    async def get_for_update(self, *, corporate_action_id: UUID) -> CorporateAction | None:
        stmt = (
            select(CorporateAction)
            .where(CorporateAction.id == corporate_action_id)
            .with_for_update()
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_event(self, *, corporate_action_id: UUID) -> CorporateAction | None:
        stmt = select(CorporateAction).where(CorporateAction.id == corporate_action_id)
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def create_event(self, ca: CorporateAction) -> CorporateAction:
        self._db.add(ca)
        await self._db.flush()
        return ca

    async def flush(self) -> None:
        await self._db.flush()

    async def list_events(
        self,
        *,
        instrument_id: UUID | None = None,
        action_type: str | None = None,
        event_status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[CorporateAction], int]:
        base = select(CorporateAction)
        count_stmt = select(func.count()).select_from(CorporateAction)
        if instrument_id is not None:
            base = base.where(CorporateAction.instrument_id == instrument_id)
            count_stmt = count_stmt.where(CorporateAction.instrument_id == instrument_id)
        if action_type is not None:
            base = base.where(CorporateAction.action_type == action_type)
            count_stmt = count_stmt.where(CorporateAction.action_type == action_type)
        if event_status is not None:
            base = base.where(CorporateAction.event_status == event_status)
            count_stmt = count_stmt.where(CorporateAction.event_status == event_status)
        total = int((await self._db.execute(count_stmt)).scalar_one())
        stmt = (
            base.order_by(CorporateAction.ex_date.desc(), CorporateAction.id.asc())
            .limit(limit)
            .offset(offset)
        )
        rows = list((await self._db.execute(stmt)).scalars().all())
        return rows, total

    async def has_applied_applications(self, *, corporate_action_id: UUID) -> bool:
        stmt = (
            select(CorporateActionApplication.id)
            .where(
                CorporateActionApplication.corporate_action_id == corporate_action_id,
                CorporateActionApplication.application_status == "APPLIED",
            )
            .limit(1)
        )
        return (await self._db.execute(stmt)).scalar_one_or_none() is not None

    async def get_application_by_id(
        self, *, user_id: UUID, application_id: UUID, portfolio_id: UUID | None = None
    ) -> CorporateActionApplication | None:
        stmt = select(CorporateActionApplication).where(
            CorporateActionApplication.id == application_id,
            CorporateActionApplication.user_id == user_id,
        )
        if portfolio_id is not None:
            stmt = stmt.where(CorporateActionApplication.portfolio_id == portfolio_id)
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_active_application(
        self, *, user_id: UUID, corporate_action_id: UUID, account_id: UUID
    ) -> CorporateActionApplication | None:
        stmt = select(CorporateActionApplication).where(
            CorporateActionApplication.user_id == user_id,
            CorporateActionApplication.corporate_action_id == corporate_action_id,
            CorporateActionApplication.account_id == account_id,
            CorporateActionApplication.application_status.notin_(("REVERSED", "FAILED")),
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def next_application_seq(
        self, *, corporate_action_id: UUID, account_id: UUID
    ) -> int:
        stmt = select(func.coalesce(func.max(CorporateActionApplication.application_seq), 0)).where(
            CorporateActionApplication.corporate_action_id == corporate_action_id,
            CorporateActionApplication.account_id == account_id,
        )
        return int((await self._db.execute(stmt)).scalar_one()) + 1

    async def save_application(
        self, app: CorporateActionApplication
    ) -> CorporateActionApplication:
        self._db.add(app)
        await self._db.flush()
        return app

    async def list_applications(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        corporate_action_id: UUID | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[CorporateActionApplication], int]:
        base = select(CorporateActionApplication).where(
            CorporateActionApplication.user_id == user_id,
            CorporateActionApplication.portfolio_id == portfolio_id,
        )
        count_stmt = select(func.count()).select_from(CorporateActionApplication).where(
            CorporateActionApplication.user_id == user_id,
            CorporateActionApplication.portfolio_id == portfolio_id,
        )
        if corporate_action_id is not None:
            base = base.where(
                CorporateActionApplication.corporate_action_id == corporate_action_id
            )
            count_stmt = count_stmt.where(
                CorporateActionApplication.corporate_action_id == corporate_action_id
            )
        if status is not None:
            base = base.where(CorporateActionApplication.application_status == status)
            count_stmt = count_stmt.where(CorporateActionApplication.application_status == status)

        total = int((await self._db.execute(count_stmt)).scalar_one())
        stmt = (
            base.order_by(
                CorporateActionApplication.created_at.desc(),
                CorporateActionApplication.id.asc(),
            )
            .limit(limit)
            .offset(offset)
        )
        rows = list((await self._db.execute(stmt)).scalars().all())
        return rows, total

    async def list_generated_transactions(
        self, *, user_id: UUID, portfolio_id: UUID, application_id: UUID
    ) -> list[Transaction]:
        stmt = (
            select(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.portfolio_id == portfolio_id,
                Transaction.corporate_action_application_id == application_id,
                Transaction.is_reversal.is_(False),
            )
            .order_by(Transaction.trade_date.asc(), Transaction.sequence_no.asc())
        )
        return list((await self._db.execute(stmt)).scalars().all())

    async def get_dividend_by_ca_account(
        self, *, user_id: UUID, account_id: UUID, corporate_action_id: UUID
    ) -> DividendRecord | None:
        rev_txn = aliased(Transaction)
        stmt = (
            select(DividendRecord)
            .join(Transaction, DividendRecord.transaction_id == Transaction.id)
            .outerjoin(
                rev_txn,
                and_(
                    rev_txn.reverses_txn_id == Transaction.id,
                    rev_txn.is_reversal.is_(True),
                ),
            )
            .where(
                DividendRecord.user_id == user_id,
                DividendRecord.account_id == account_id,
                DividendRecord.corporate_action_id == corporate_action_id,
                Transaction.status != "reversed",
                rev_txn.id.is_(None),
            )
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def create_dividend_record(self, record: DividendRecord) -> DividendRecord:
        self._db.add(record)
        await self._db.flush()
        return record

    async def get_fx_rate(
        self, *, base_currency: str, quote_currency: str, on_or_before: date
    ) -> CurrencyExchangeRate | None:
        stmt = (
            select(CurrencyExchangeRate)
            .where(
                CurrencyExchangeRate.base_currency == base_currency,
                CurrencyExchangeRate.quote_currency == quote_currency,
                CurrencyExchangeRate.rate_date <= on_or_before,
            )
            .order_by(CurrencyExchangeRate.rate_date.desc(), CurrencyExchangeRate.rate_timestamp.desc())
            .limit(1)
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def create_reconciliation_record(
        self, record: ReconciliationRecord
    ) -> ReconciliationRecord:
        if record.run_id is None:
            record.run_id = uuid4()
        if record.statement_date is None:
            record.statement_date = record.as_of_date
        if not record.tolerance_policy_version:
            record.tolerance_policy_version = "v1"
        if not record.run_key_sha256:
            raw = "|".join(
                [
                    str(record.user_id),
                    str(record.portfolio_id),
                    str(record.account_id) if record.account_id else "",
                    record.source_side,
                    str(record.import_id) if record.import_id else "",
                    record.statement_date.isoformat(),
                    record.as_of_date.isoformat(),
                    record.reconciliation_scope,
                    str(record.instrument_id) if record.instrument_id else "",
                    record.external_position_key or "",
                    record.unit_or_currency or "",
                    record.tolerance_policy_version,
                    str(record.run_id),
                ]
            )
            record.run_key_sha256 = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        self._db.add(record)
        await self._db.flush()
        return record

    async def rotate_instrument_identifier(
        self,
        *,
        instrument_id: UUID,
        id_type: str,
        new_value: str,
        effective_date: date,
    ) -> InstrumentIdentifier:
        """Close prior active identifier of ``id_type`` without mutating history and add new one."""
        stmt = (
            select(InstrumentIdentifier)
            .where(
                InstrumentIdentifier.instrument_id == instrument_id,
                InstrumentIdentifier.id_type == id_type,
                InstrumentIdentifier.effective_to.is_(None),
            )
            .order_by(InstrumentIdentifier.effective_from.desc())
        )
        active_rows = list((await self._db.execute(stmt)).scalars().all())
        prior_end = effective_date - timedelta(days=1)
        for row in active_rows:
            if row.effective_from <= prior_end:
                row.effective_to = prior_end
            row.is_primary = False

        new_ident = InstrumentIdentifier(
            instrument_id=instrument_id,
            id_type=id_type,
            id_value=new_value,
            effective_from=effective_date,
            effective_to=None,
            is_primary=True,
        )
        self._db.add(new_ident)
        await self._db.flush()
        return new_ident
