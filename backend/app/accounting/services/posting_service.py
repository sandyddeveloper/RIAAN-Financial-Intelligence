"""Deterministic, atomic double-entry ledger posting service."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.repositories.containers import (
    AccountRepository,
    InstrumentRepository,
    PortfolioRepository,
)
from app.accounting.repositories.ledger import TransactionRepository
from app.accounting.services.commands import PostedTransactionResult, PostTransactionCommand
from app.accounting.services.projections import apply_ledger_projections
from app.accounting.services.validation import (
    classify_integrity_error,
    derive_scoped_dedup_hash,
    validate_post_command,
)
from app.core.audit import append_audit_event
from app.core.exceptions import NotFoundError
from app.db.models.accounting import Transaction, TransactionEntry, TransactionFee


def _to_posted_result(
    txn: Transaction, *, idempotent_replay: bool = False
) -> PostedTransactionResult:
    return PostedTransactionResult(
        transaction_id=txn.id,
        portfolio_id=txn.portfolio_id,
        account_id=txn.account_id,
        txn_type=txn.txn_type,
        sequence_no=txn.sequence_no,
        currency=txn.currency,
        base_currency=txn.base_currency,
        gross_amount=txn.gross_amount,
        total_fees=txn.total_fees,
        total_taxes=txn.total_taxes,
        total_fees_base=txn.total_fees_base,
        total_taxes_base=txn.total_taxes_base,
        net_amount=txn.net_amount,
        dedup_hash=txn.dedup_hash,
        settlement_status=txn.settlement_status,
        settlement_date=txn.settlement_date,
        is_reversal=txn.is_reversal,
        reverses_txn_id=txn.reverses_txn_id,
        idempotent_replay=idempotent_replay,
    )


class PostingService:
    """Validates and atomically posts double-entry transactions to PostgreSQL."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._portfolio_repo = PortfolioRepository(db)
        self._account_repo = AccountRepository(db)
        self._instrument_repo = InstrumentRepository(db)
        self._txn_repo = TransactionRepository(db)

    async def post_transaction(
        self, cmd: PostTransactionCommand, *, commit: bool = False
    ) -> PostedTransactionResult:
        """Validate, lock portfolio, enforce idempotency, post ledger + projections + audit."""
        portfolio = await self._portfolio_repo.get_by_id(
            user_id=cmd.user_id, portfolio_id=cmd.portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")

        account = await self._account_repo.get_by_id(
            user_id=cmd.user_id, account_id=cmd.account_id, portfolio_id=cmd.portfolio_id
        )
        if account is None:
            raise NotFoundError("Account not found in portfolio.")

        await self._portfolio_repo.acquire_portfolio_lock(portfolio_id=portfolio.id)

        dedup_hash = derive_scoped_dedup_hash(
            user_id=cmd.user_id,
            portfolio_id=cmd.portfolio_id,
            account_id=cmd.account_id,
            idempotency_key=cmd.idempotency_key,
            explicit_dedup_hash=cmd.dedup_hash,
        )

        existing = await self._txn_repo.get_by_dedup_hash(
            user_id=cmd.user_id,
            portfolio_id=cmd.portfolio_id,
            account_id=cmd.account_id,
            dedup_hash=dedup_hash,
        )
        if existing is not None:
            return _to_posted_result(existing, idempotent_replay=True)

        instrument_ids: set[UUID] = set()
        for leg in cmd.legs:
            if leg.instrument_id is not None:
                instrument_ids.add(leg.instrument_id)
        for fee in cmd.fees:
            if fee.fee_instrument_id is not None:
                instrument_ids.add(fee.fee_instrument_id)
        instruments = await self._instrument_repo.get_many_by_ids(instrument_ids=instrument_ids)

        validated = validate_post_command(
            cmd,
            portfolio_base_currency=portfolio.base_currency,
            instruments=instruments,
            dedup_hash=dedup_hash,
        )

        seq_no = await self._txn_repo.next_sequence_no(
            portfolio_id=portfolio.id, trade_date=cmd.trade_date
        )
        now_ts = datetime.now(timezone.utc)
        txn_id = uuid4()

        txn = Transaction(
            id=txn_id,
            user_id=cmd.user_id,
            portfolio_id=portfolio.id,
            account_id=account.id,
            txn_type=validated.txn_type.value,
            txn_subtype=cmd.txn_subtype,
            status="posted",
            trade_date=cmd.trade_date,
            settlement_date=cmd.settlement_date,
            settlement_status=validated.settlement_status.value,
            effective_at=cmd.effective_at,
            sequence_no=seq_no,
            currency=validated.currency,
            fx_rate_to_base=validated.fx_rate_to_base,
            base_currency=validated.base_currency,
            gross_amount=validated.gross_amount,
            total_fees=validated.total_fees,
            total_taxes=validated.total_taxes,
            total_fees_base=validated.total_fees_base,
            total_taxes_base=validated.total_taxes_base,
            net_amount=validated.net_amount,
            is_external_cash_flow=cmd.is_external_cash_flow,
            source_type=validated.source_type.value,
            import_id=cmd.import_id,
            import_record_id=cmd.import_record_id,
            corporate_action_id=cmd.corporate_action_id,
            corporate_action_application_id=cmd.corporate_action_application_id,
            external_ref_id=cmd.external_ref_id,
            correlation_id=cmd.correlation_id,
            reverses_txn_id=None,
            is_reversal=False,
            dedup_hash=validated.dedup_hash,
            notes=cmd.notes,
            metadata_json=dict(cmd.metadata_json),
            created_at=now_ts,
        )

        entries: list[TransactionEntry] = []
        entry_id_by_line: dict[int, UUID] = {}
        for leg in validated.legs:
            entry_id = uuid4()
            entry_id_by_line[leg.line_no] = entry_id
            entries.append(
                TransactionEntry(
                    id=entry_id,
                    transaction_id=txn_id,
                    line_no=leg.line_no,
                    entry_account_type=leg.entry_account_type.value,
                    instrument_id=leg.instrument_id,
                    direction=leg.direction.value,
                    quantity=leg.quantity,
                    unit_price=leg.unit_price,
                    amount=leg.amount,
                    capitalized_fee_amount=leg.capitalized_fee_amount,
                    capitalized_fee_base_amount=leg.capitalized_fee_base_amount,
                    currency=leg.currency,
                    fx_rate_to_base=leg.fx_rate_to_base,
                    base_amount=leg.base_amount,
                    base_currency=leg.base_currency,
                    memo=leg.memo,
                    created_at=now_ts,
                )
            )

        fees: list[TransactionFee] = []
        for fee in validated.fees:
            fees.append(
                TransactionFee(
                    id=uuid4(),
                    transaction_id=txn_id,
                    journal_entry_id=entry_id_by_line[fee.journal_entry_line_no],
                    reverses_fee_id=None,
                    fee_type=fee.fee_type.value,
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
                transaction=txn, entries=entries, fees=fees
            )
            await apply_ledger_projections(
                self._db,
                txn=txn,
                entries=entries,
                instruments=instruments,
                now_ts=now_ts,
            )
            await append_audit_event(
                self._db,
                event_type="accounting.transaction.posted",
                actor_type="user",
                actor_id=cmd.user_id,
                resource_type="transaction",
                resource_id=str(txn.id),
                action_metadata={
                    "portfolio_id": str(portfolio.id),
                    "account_id": str(account.id),
                    "txn_type": txn.txn_type,
                    "sequence_no": txn.sequence_no,
                    "correlation_id": str(cmd.correlation_id) if cmd.correlation_id else None,
                    "external_ref_id": cmd.external_ref_id,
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

        return _to_posted_result(txn, idempotent_replay=False)
