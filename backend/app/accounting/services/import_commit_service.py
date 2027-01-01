"""Stage 3 selective atomic batch commit for validated ``ExternalImport`` batches."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.errors import InvalidFinancialValueError
from app.accounting.repositories.containers import AccountRepository, PortfolioRepository
from app.accounting.repositories.ingestion import IngestionRepository
from app.accounting.schemas.ingestion import ExternalImportStageOutput
from app.accounting.services.commands import FeeInput, JournalLegInput, PostTransactionCommand
from app.accounting.services.import_dedup import (
    ExistingLedgerCandidate,
    _find_fuzzy_match,
    build_economic_tuple_key,
)
from app.accounting.services.import_normalization import NormalizedImportRow
from app.accounting.services.ingestion_service import _to_stage_output
from app.accounting.services.posting_service import PostingService
from app.accounting.types import (
    EntryAccountType,
    EntryDirection,
    FeeType,
    SettlementStatus,
    SourceType,
    TxnType,
)
from app.core.audit import append_audit_event
from app.core.exceptions import ConflictError, NotFoundError
from app.db.models.accounting import ExternalImport, ImportRecord

_ZERO = Decimal("0")


@dataclass(frozen=True)
class DuplicateDecisionInput:
    """User resolution decision for a ``DUPLICATE_SUSPECTED`` row."""

    action: Literal["commit", "skip"]
    reason: str


def _build_post_command_for_record(
    *,
    user_id: UUID,
    portfolio_id: UUID,
    account_id: UUID,
    imp: ExternalImport,
    rec: ImportRecord,
    base_currency: str,
) -> PostTransactionCommand:
    norm = rec.normalized_json or {}
    txn_type = TxnType(norm["txn_type"])
    trade_date = date.fromisoformat(norm["trade_date"])
    exec_ts_raw = norm.get("execution_timestamp_utc")
    effective_at = (
        datetime.fromisoformat(exec_ts_raw)
        if exec_ts_raw
        else datetime(trade_date.year, trade_date.month, trade_date.day, tzinfo=timezone.utc)
    )
    currency = norm["currency"]
    qty = Decimal(norm["quantity"])
    unit_price = Decimal(norm["unit_price"])
    gross_amount = Decimal(norm["gross_amount"])
    fees_amount = Decimal(norm["fees_amount"])
    taxes_amount = Decimal(norm["taxes_amount"])
    net_amount = Decimal(norm["net_amount"])
    inst_id = UUID(norm["instrument_id"]) if norm.get("instrument_id") else None
    ext_ref_id = norm.get("external_ref_id")

    legs: list[JournalLegInput] = []
    fees: list[FeeInput] = []

    if txn_type == TxnType.BUY:
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.ASSET_POSITION,
                direction=EntryDirection.DEBIT,
                amount=gross_amount,
                currency=currency,
                instrument_id=inst_id,
                quantity=qty,
                unit_price=unit_price,
            )
        )
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.CASH,
                direction=EntryDirection.CREDIT,
                amount=net_amount,
                currency=currency,
            )
        )
    elif txn_type == TxnType.SELL:
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.CASH,
                direction=EntryDirection.DEBIT,
                amount=net_amount,
                currency=currency,
            )
        )
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.ASSET_POSITION,
                direction=EntryDirection.CREDIT,
                amount=gross_amount,
                currency=currency,
                instrument_id=inst_id,
                quantity=qty,
                unit_price=unit_price,
            )
        )
    elif txn_type == TxnType.DIVIDEND:
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.CASH,
                direction=EntryDirection.DEBIT,
                amount=net_amount,
                currency=currency,
            )
        )
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.INCOME_DIVIDEND,
                direction=EntryDirection.CREDIT,
                amount=gross_amount,
                currency=currency,
                instrument_id=inst_id,
            )
        )
    elif txn_type == TxnType.INTEREST:
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.CASH,
                direction=EntryDirection.DEBIT,
                amount=net_amount,
                currency=currency,
            )
        )
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.INCOME_INTEREST,
                direction=EntryDirection.CREDIT,
                amount=gross_amount,
                currency=currency,
            )
        )
    elif txn_type == TxnType.DEPOSIT:
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.CASH,
                direction=EntryDirection.DEBIT,
                amount=net_amount,
                currency=currency,
            )
        )
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.EXTERNAL_CAPITAL,
                direction=EntryDirection.CREDIT,
                amount=net_amount,
                currency=currency,
            )
        )
    elif txn_type == TxnType.WITHDRAWAL:
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.EXTERNAL_CAPITAL,
                direction=EntryDirection.DEBIT,
                amount=net_amount,
                currency=currency,
            )
        )
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.CASH,
                direction=EntryDirection.CREDIT,
                amount=net_amount,
                currency=currency,
            )
        )
    elif txn_type == TxnType.FEES:
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.EXPENSE_FEE,
                direction=EntryDirection.DEBIT,
                amount=net_amount,
                currency=currency,
            )
        )
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.CASH,
                direction=EntryDirection.CREDIT,
                amount=net_amount,
                currency=currency,
            )
        )
        fees.append(
            FeeInput(
                fee_type=FeeType.BROKERAGE,
                is_tax=False,
                capitalized_in_cost=False,
                amount=net_amount,
                currency=currency,
                journal_entry_line_no=1,
            )
        )
    elif txn_type == TxnType.TAX:
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.EXPENSE_TAX,
                direction=EntryDirection.DEBIT,
                amount=net_amount,
                currency=currency,
            )
        )
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.CASH,
                direction=EntryDirection.CREDIT,
                amount=net_amount,
                currency=currency,
            )
        )
        tax_fee_type = (
            FeeType.STAMP_DUTY
            if norm.get("txn_subtype") == "stamp_duty"
            else FeeType.STT
        )
        fees.append(
            FeeInput(
                fee_type=tax_fee_type,
                is_tax=True,
                capitalized_in_cost=False,
                amount=net_amount,
                currency=currency,
                journal_entry_line_no=1,
            )
        )
    else:
        raise InvalidFinancialValueError(
            f"Transaction type {txn_type.value} is not supported in batch commit."
        )

    if fees_amount > _ZERO and txn_type != TxnType.FEES:
        fee_line = len(legs) + 1
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.EXPENSE_FEE,
                direction=EntryDirection.DEBIT,
                amount=fees_amount,
                currency=currency,
            )
        )
        fees.append(
            FeeInput(
                fee_type=FeeType.BROKERAGE,
                is_tax=False,
                capitalized_in_cost=False,
                amount=fees_amount,
                currency=currency,
                journal_entry_line_no=fee_line,
            )
        )

    if taxes_amount > _ZERO and txn_type != TxnType.TAX:
        tax_line = len(legs) + 1
        legs.append(
            JournalLegInput(
                entry_account_type=EntryAccountType.EXPENSE_TAX,
                direction=EntryDirection.DEBIT,
                amount=taxes_amount,
                currency=currency,
            )
        )
        fees.append(
            FeeInput(
                fee_type=FeeType.STT,
                is_tax=True,
                capitalized_in_cost=False,
                amount=taxes_amount,
                currency=currency,
                journal_entry_line_no=tax_line,
            )
        )

    return PostTransactionCommand(
        user_id=user_id,
        portfolio_id=portfolio_id,
        account_id=account_id,
        txn_type=txn_type,
        txn_subtype=norm.get("txn_subtype"),
        trade_date=trade_date,
        settlement_date=trade_date,
        settlement_status=SettlementStatus.CONFIRMED,
        effective_at=effective_at,
        currency=currency,
        gross_amount=gross_amount if gross_amount > _ZERO else net_amount,
        net_amount=net_amount,
        is_external_cash_flow=txn_type in {TxnType.DEPOSIT, TxnType.WITHDRAWAL},
        source_type=SourceType(imp.source_type),
        import_id=imp.id,
        import_record_id=rec.id,
        external_ref_id=ext_ref_id,
        dedup_hash=rec.candidate_dedup_hash,
        legs=tuple(legs),
        fees=tuple(fees),
    )


class ImportCommitService:
    """Selective atomic batch commit for validated ``ExternalImport`` rows."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._port_repo = PortfolioRepository(db)
        self._acct_repo = AccountRepository(db)
        self._repo = IngestionRepository(db)
        self._posting = PostingService(db)

    async def commit_import_batch(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        import_id: UUID,
        suspected_decisions: dict[UUID, DuplicateDecisionInput] | None = None,
    ) -> ExternalImportStageOutput:
        portfolio = await self._port_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")

        # Acquire portfolio lock FIRST, then lock ExternalImport & ImportRecords.
        await self._port_repo.acquire_portfolio_lock(portfolio_id=portfolio.id)
        imp = await self._repo.get_import_for_update(
            user_id=user_id, portfolio_id=portfolio.id, import_id=import_id
        )
        if imp is None:
            raise NotFoundError("ExternalImport not found.")

        if imp.status in {"COMMITTED", "PARTIALLY_FAILED"}:
            return _to_stage_output(imp, idempotent_replay=True)

        if imp.status not in {"VALIDATED", "PREVIEWED"}:
            raise ConflictError(
                f"Import {imp.id} in status {imp.status!r} cannot be committed."
            )

        records = await self._repo.get_import_records_for_update(import_id=imp.id)
        decisions = suspected_decisions or {}
        now_iso = datetime.now(timezone.utc).isoformat()

        # 1. Validate & persist DUPLICATE_SUSPECTED decisions (immutable once set).
        for rec in records:
            if rec.status != "DUPLICATE_SUSPECTED":
                continue
            dec = decisions.get(rec.id)
            if dec is None:
                raise InvalidFinancialValueError(
                    f"ImportRecord {rec.id} (DUPLICATE_SUSPECTED) requires an explicit 'commit' or 'skip' decision."
                )
            if not dec.reason or len(dec.reason.strip()) < 3:
                raise InvalidFinancialValueError(
                    "Duplicate resolution decision requires a reason (min 3 characters)."
                )
            norm = dict(rec.normalized_json or {})
            norm["resolution"] = {
                "decided_by": str(user_id),
                "decided_at": now_iso,
                "action": dec.action,
                "reason": dec.reason.strip(),
                "candidate_match_txn_id": norm.get("suspected_match_txn_id"),
            }
            rec.normalized_json = norm
            await append_audit_event(
                self._db,
                event_type="import_duplicate_decision",
                actor_type="user",
                actor_id=user_id,
                resource_type="import_record",
                resource_id=str(rec.id),
                action_metadata={
                    "import_id": str(imp.id),
                    "action": dec.action,
                    "reason": dec.reason.strip(),
                },
            )
            if dec.action == "skip":
                rec.status = "SKIPPED_BY_USER"

        # 2. Identify committable records and re-verify duplicates under portfolio lock.
        committable = [
            rec
            for rec in records
            if rec.record_kind in {"transaction", "dividend"}
            and rec.status in {"VALID", "DUPLICATE_SUSPECTED"}
            and rec.posted_txn_id is None
        ]

        if committable and imp.account_id is None:
            raise InvalidFinancialValueError(
                "account_id is required on ExternalImport to commit transaction or dividend rows."
            )

        if committable and imp.account_id is not None:
            existing_ext_refs = await self._repo.get_non_reversed_external_refs(
                user_id=user_id, portfolio_id=portfolio.id, account_id=imp.account_id
            )
            existing_econ_counts = await self._repo.get_non_reversed_economic_counts(
                user_id=user_id, portfolio_id=portfolio.id, account_id=imp.account_id
            )
            commit_dates = [
                date.fromisoformat((rec.normalized_json or {})["trade_date"])
                for rec in committable
                if (rec.normalized_json or {}).get("trade_date")
            ]
            fuzzy_candidates = (
                await self._repo.get_fuzzy_ledger_candidates(
                    user_id=user_id,
                    portfolio_id=portfolio.id,
                    account_id=imp.account_id,
                    min_date=min(commit_dates) - timedelta(days=1),
                    max_date=max(commit_dates) + timedelta(days=1),
                )
                if commit_dates
                else []
            )

            newly_flagged_duplicates = False
            to_post: list[ImportRecord] = []
            in_batch_candidates: list[ExistingLedgerCandidate] = []

            for rec in committable:
                norm = dict(rec.normalized_json or {})
                inst_id = UUID(norm["instrument_id"]) if norm.get("instrument_id") else None
                t_date = date.fromisoformat(norm["trade_date"])

                if rec.record_kind == "dividend" and inst_id is not None:
                    if await self._repo.has_applied_dividend_ca(
                        user_id=user_id,
                        portfolio_id=portfolio.id,
                        account_id=imp.account_id,
                        instrument_id=inst_id,
                        min_date=t_date - timedelta(days=3),
                        max_date=t_date + timedelta(days=3),
                    ):
                        rec.status = "DUPLICATE_EXACT"
                        continue

                if rec.status == "VALID":
                    ext_ref = norm.get("external_ref_id")
                    econ_key = build_economic_tuple_key(
                        portfolio_id=portfolio.id,
                        account_id=imp.account_id,
                        instrument_id=inst_id,
                        txn_type=norm["txn_type"],
                        trade_date=t_date,
                        quantity=Decimal(norm["quantity"]),
                        unit_price=Decimal(norm["unit_price"]),
                        net_amount=Decimal(norm["net_amount"]),
                        currency=norm["currency"],
                    )
                    if ext_ref:
                        ledger_matches = existing_ext_refs.get((imp.source_type, ext_ref), [])
                        if ledger_matches:
                            if any(
                                build_economic_tuple_key(
                                    portfolio_id=portfolio.id,
                                    account_id=imp.account_id,
                                    instrument_id=c.instrument_id,
                                    txn_type=c.txn_type,
                                    trade_date=c.trade_date,
                                    quantity=c.quantity,
                                    unit_price=c.unit_price,
                                    net_amount=c.net_amount,
                                    currency=c.currency,
                                )
                                == econ_key
                                for c in ledger_matches
                            ):
                                rec.status = "DUPLICATE_EXACT"
                                continue
                            rec.status = "DUPLICATE_SUSPECTED"
                            norm["suspected_match_txn_id"] = str(ledger_matches[0].txn_id)
                            rec.normalized_json = norm
                            newly_flagged_duplicates = True
                            continue
                    elif existing_econ_counts.get(econ_key, 0) > 0:
                        rec.status = "DUPLICATE_EXACT"
                        continue

                    row_proxy = NormalizedImportRow(
                        row_number=rec.row_number,
                        record_kind=rec.record_kind,
                        txn_type=norm["txn_type"],
                        trade_date=t_date,
                        execution_timestamp_utc=None,
                        currency=norm["currency"],
                        quantity=Decimal(norm["quantity"]),
                        unit_price=Decimal(norm["unit_price"]),
                        gross_amount=Decimal(norm["gross_amount"]),
                        fees_amount=Decimal(norm["fees_amount"]),
                        taxes_amount=Decimal(norm["taxes_amount"]),
                        net_amount=Decimal(norm["net_amount"]),
                        external_ref_id=ext_ref,
                        instrument_hints=[],
                        instrument_id=inst_id,
                        validation_errors=[],
                    )
                    fuzzy = _find_fuzzy_match(
                        row=row_proxy,
                        source_type=imp.source_type,
                        fuzzy_candidates=fuzzy_candidates + in_batch_candidates,
                    )
                    if fuzzy is not None:
                        rec.status = "DUPLICATE_SUSPECTED"
                        norm["suspected_match_txn_id"] = str(fuzzy.txn_id)
                        rec.normalized_json = norm
                        newly_flagged_duplicates = True
                        continue

                    in_batch_candidates.append(
                        ExistingLedgerCandidate(
                            txn_id=rec.id,
                            source_type=imp.source_type,
                            external_ref_id=ext_ref,
                            instrument_id=inst_id,
                            txn_type=norm["txn_type"],
                            trade_date=t_date,
                            currency=norm["currency"],
                            net_amount=Decimal(norm["net_amount"]),
                            quantity=Decimal(norm["quantity"]),
                            unit_price=Decimal(norm["unit_price"]),
                        )
                    )

                to_post.append(rec)

            if newly_flagged_duplicates:
                imp.valid_rows = sum(1 for r in records if r.status == "VALID")
                imp.duplicate_rows = sum(
                    1
                    for r in records
                    if r.status in {"DUPLICATE_EXACT", "DUPLICATE_SUSPECTED"}
                )
                imp.error_rows = sum(1 for r in records if r.status == "INVALID")
                imp.status = "VALIDATED"
                await append_audit_event(
                    self._db,
                    event_type="import_commit_requires_duplicate_review",
                    actor_type="user",
                    actor_id=user_id,
                    resource_type="external_import",
                    resource_id=str(imp.id),
                    action_metadata={"duplicate_rows": imp.duplicate_rows},
                )
                await self._db.flush()
                return _to_stage_output(imp, idempotent_replay=False)

            for rec in to_post:
                cmd = _build_post_command_for_record(
                    user_id=user_id,
                    portfolio_id=portfolio.id,
                    account_id=imp.account_id,
                    imp=imp,
                    rec=rec,
                    base_currency=portfolio.base_currency,
                )
                posted = await self._posting.post_transaction(cmd)
                rec.status = "COMMITTED"
                rec.posted_txn_id = posted.transaction_id

        # 3. Update batch counters and status.
        imp.committed_rows = sum(1 for r in records if r.status == "COMMITTED")
        imp.duplicate_rows = sum(
            1 for r in records if r.status in {"DUPLICATE_EXACT", "DUPLICATE_SUSPECTED"}
        )
        imp.error_rows = sum(1 for r in records if r.status == "INVALID")
        imp.committed_at = datetime.now(timezone.utc)
        imp.status = "PARTIALLY_FAILED" if imp.error_rows > 0 else "COMMITTED"

        await append_audit_event(
            self._db,
            event_type="import_batch_committed",
            actor_type="user",
            actor_id=user_id,
            resource_type="external_import",
            resource_id=str(imp.id),
            action_metadata={
                "status": imp.status,
                "committed_rows": imp.committed_rows,
                "duplicate_rows": imp.duplicate_rows,
                "error_rows": imp.error_rows,
            },
        )
        await self._db.flush()
        return _to_stage_output(imp, idempotent_replay=False)
