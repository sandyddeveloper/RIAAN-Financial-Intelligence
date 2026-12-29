"""Atomic transaction reversal service preserving full ledger immutability."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.errors import (
    DuplicateTransactionError,
    ImmutableRecordError,
    InvalidFinancialValueError,
)
from app.accounting.repositories.containers import InstrumentRepository, PortfolioRepository
from app.accounting.repositories.ledger import TransactionRepository
from app.accounting.services.commands import PostedTransactionResult, ReverseTransactionCommand
from app.accounting.services.posting_service import _to_posted_result
from app.accounting.services.projections import apply_ledger_projections
from app.accounting.services.validation import classify_integrity_error
from app.accounting.types import EntryDirection, SourceType, TxnType
from app.core.audit import append_audit_event
from app.core.exceptions import NotFoundError
from app.db.models.accounting import Transaction, TransactionEntry, TransactionFee


def _reversal_dedup_hash(
    *,
    user_id: UUID,
    portfolio_id: UUID,
    orig_txn_id: UUID,
    idempotency_key: str | None,
) -> str:
    key = (idempotency_key or f"reverse:{orig_txn_id}").strip()
    material = f"{user_id}:{portfolio_id}:reversal:{orig_txn_id}:{key}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class ReversalService:
    """Creates compensating ``REVERSAL`` transactions without mutating originals."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._portfolio_repo = PortfolioRepository(db)
        self._instrument_repo = InstrumentRepository(db)
        self._txn_repo = TransactionRepository(db)

    async def reverse_transaction(
        self, cmd: ReverseTransactionCommand, *, commit: bool = False
    ) -> PostedTransactionResult:
        """Atomically reverse an existing posted transaction."""
        if not cmd.notes or not cmd.notes.strip():
            raise InvalidFinancialValueError("Reversal requires non-empty notes.")

        portfolio = await self._portfolio_repo.get_by_id(
            user_id=cmd.user_id, portfolio_id=cmd.portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")

        await self._portfolio_repo.acquire_portfolio_lock(portfolio_id=portfolio.id)

        orig = await self._txn_repo.get_by_id(
            user_id=cmd.user_id,
            transaction_id=cmd.transaction_id,
            portfolio_id=cmd.portfolio_id,
        )
        if orig is None:
            raise NotFoundError("Transaction not found in portfolio.")

        if orig.is_reversal or orig.txn_type == TxnType.REVERSAL.value:
            raise ImmutableRecordError("Cannot reverse a REVERSAL transaction.")

        dedup_hash = _reversal_dedup_hash(
            user_id=cmd.user_id,
            portfolio_id=cmd.portfolio_id,
            orig_txn_id=orig.id,
            idempotency_key=cmd.idempotency_key,
        )

        existing_reversal = await self._txn_repo.get_reversal_for(
            user_id=cmd.user_id, portfolio_id=cmd.portfolio_id, reverses_txn_id=orig.id
        )
        if existing_reversal is not None:
            if cmd.idempotency_key is not None and existing_reversal.dedup_hash == dedup_hash:
                return _to_posted_result(existing_reversal, idempotent_replay=True)
            raise DuplicateTransactionError(
                f"Transaction {orig.id} has already been reversed by {existing_reversal.id}."
            )

        orig_entries = await self._txn_repo.list_entries(transaction_id=orig.id)
        orig_fees = await self._txn_repo.list_fees(transaction_id=orig.id)

        instrument_ids: set[UUID] = set()
        for entry in orig_entries:
            if entry.instrument_id is not None:
                instrument_ids.add(entry.instrument_id)
        for fee in orig_fees:
            if fee.fee_instrument_id is not None:
                instrument_ids.add(fee.fee_instrument_id)
        instruments = await self._instrument_repo.get_many_by_ids(instrument_ids=instrument_ids)

        seq_no = await self._txn_repo.next_sequence_no(
            portfolio_id=portfolio.id, trade_date=orig.trade_date
        )
        now_ts = datetime.now(timezone.utc)
        rev_id = uuid4()

        # Inherit original trade_date, settlement_date, and settlement_status so
        # unsettled/unconfirmed cash buckets cancel cleanly.
        rev_txn = Transaction(
            id=rev_id,
            user_id=cmd.user_id,
            portfolio_id=portfolio.id,
            account_id=orig.account_id,
            txn_type=TxnType.REVERSAL.value,
            txn_subtype="reversal_of_posted",
            status="posted",
            trade_date=orig.trade_date,
            settlement_date=orig.settlement_date,
            settlement_status=orig.settlement_status,
            effective_at=now_ts,
            sequence_no=seq_no,
            currency=orig.currency,
            fx_rate_to_base=orig.fx_rate_to_base,
            base_currency=orig.base_currency,
            gross_amount=orig.gross_amount,
            total_fees=orig.total_fees,
            total_taxes=orig.total_taxes,
            total_fees_base=orig.total_fees_base,
            total_taxes_base=orig.total_taxes_base,
            net_amount=orig.net_amount,
            is_external_cash_flow=orig.is_external_cash_flow,
            source_type=SourceType.SYSTEM_REVERSAL.value,
            correlation_id=cmd.correlation_id or orig.correlation_id,
            reverses_txn_id=orig.id,
            is_reversal=True,
            dedup_hash=dedup_hash,
            notes=cmd.notes.strip(),
            metadata_json={"reverses_txn_id": str(orig.id)},
            created_at=now_ts,
        )

        entry_map: dict[UUID, UUID] = {}
        rev_entries: list[TransactionEntry] = []
        for entry in orig_entries:
            new_entry_id = uuid4()
            entry_map[entry.id] = new_entry_id
            flipped_dir = (
                EntryDirection.CREDIT.value
                if entry.direction == EntryDirection.DEBIT.value
                else EntryDirection.DEBIT.value
            )
            rev_entries.append(
                TransactionEntry(
                    id=new_entry_id,
                    transaction_id=rev_id,
                    line_no=entry.line_no,
                    entry_account_type=entry.entry_account_type,
                    instrument_id=entry.instrument_id,
                    direction=flipped_dir,
                    quantity=entry.quantity,
                    unit_price=entry.unit_price,
                    amount=entry.amount,
                    capitalized_fee_amount=entry.capitalized_fee_amount,
                    capitalized_fee_base_amount=entry.capitalized_fee_base_amount,
                    currency=entry.currency,
                    fx_rate_to_base=entry.fx_rate_to_base,
                    base_amount=entry.base_amount,
                    base_currency=entry.base_currency,
                    memo=entry.memo,
                    created_at=now_ts,
                )
            )

        rev_fees: list[TransactionFee] = []
        for fee in orig_fees:
            rev_fees.append(
                TransactionFee(
                    id=uuid4(),
                    transaction_id=rev_id,
                    journal_entry_id=entry_map[fee.journal_entry_id],
                    reverses_fee_id=fee.id,
                    fee_type=fee.fee_type,
                    is_tax=fee.is_tax,
                    capitalized_in_cost=fee.capitalized_in_cost,
                    amount=fee.amount,
                    currency=fee.currency,
                    fx_rate_to_base=fee.fx_rate_to_base,
                    base_amount=fee.base_amount,
                    base_currency=fee.base_currency,
                    fee_instrument_id=fee.fee_instrument_id,
                    fee_instrument_qty=fee.fee_instrument_qty,
                    notes=fee.notes,
                    created_at=now_ts,
                )
            )

        try:
            await self._txn_repo.insert_transaction_graph(
                transaction=rev_txn, entries=rev_entries, fees=rev_fees
            )
            await apply_ledger_projections(
                self._db,
                txn=rev_txn,
                entries=rev_entries,
                instruments=instruments,
                now_ts=now_ts,
            )
            await append_audit_event(
                self._db,
                event_type="accounting.transaction.reversed",
                actor_type="user",
                actor_id=cmd.user_id,
                resource_type="transaction",
                resource_id=str(rev_txn.id),
                action_metadata={
                    "portfolio_id": str(portfolio.id),
                    "account_id": str(orig.account_id),
                    "reverses_txn_id": str(orig.id),
                    "sequence_no": rev_txn.sequence_no,
                    "correlation_id": str(rev_txn.correlation_id)
                    if rev_txn.correlation_id
                    else None,
                },
            )
            if commit:
                await self._db.commit()
        except IntegrityError as exc:
            if commit:
                await self._db.rollback()
            classify_integrity_error(exc)
        except Exception:
            if commit:
                await self._db.rollback()
            raise

        return _to_posted_result(rev_txn, idempotent_replay=False)
