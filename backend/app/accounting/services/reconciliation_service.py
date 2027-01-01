"""Stage 3 3-way reconciliation engine with repeatable run keys and constrained resolution."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.accounting.decimal_ctx import quantize_fiat, quantize_qty
from app.accounting.errors import InvalidFinancialValueError, MissingPositionSnapshotError
from app.accounting.repositories.containers import AccountRepository, PortfolioRepository
from app.accounting.repositories.ingestion import IngestionRepository
from app.accounting.services.commands import JournalLegInput, PostTransactionCommand
from app.accounting.services.posting_service import PostingService
from app.accounting.services.valuation_calc import resolve_fx_rate
from app.accounting.services.valuation_service import PortfolioValuationService
from app.accounting.types import (
    EntryAccountType,
    EntryDirection,
    SettlementStatus,
    SourceType,
    TxnType,
)
from app.core.audit import append_audit_event
from app.core.exceptions import ConflictError, NotFoundError
from app.db.models.accounting import (
    Account,
    AssetCategory,
    CorporateActionApplication,
    FinancialInstrument,
    ImportRecord,
    Portfolio,
    PositionSnapshot,
    ReconciliationRecord,
    Transaction,
    TransactionEntry,
)
from app.db.models.audit import AuditEvent

_TOLERANCE_QUANT = Decimal("0.000000000001")
_ZERO_12 = Decimal("0.000000000000")
_CAS_SOURCES = frozenset({"cas_cams", "cas_kfintech", "cas_nsdl_cdsl"})
_RESOLVED_STATUSES = frozenset(
    {"RESOLVED_BY_ADJUSTMENT", "RESOLVED_BY_IMPORT", "ACCEPTED_VARIANCE"}
)


@dataclass(frozen=True)
class ExternalReconciliationInput:
    """Single external holding or cash balance item to compare against the ledger."""

    reconciliation_scope: Literal[
        "HOLDING_QTY",
        "COST_BASIS",
        "CASH_BALANCE",
        "MISSING_IN_LEDGER",
        "MISSING_IN_EXTERNAL",
        "FOLIO_MISMATCH",
    ]
    source_side: Literal[
        "broker_statement",
        "cas_cams",
        "cas_kfintech",
        "cas_nsdl_cdsl",
        "manual_check",
    ]
    statement_date: date
    external_value: Decimal | None
    account_id: UUID | None = None
    import_id: UUID | None = None
    instrument_id: UUID | None = None
    external_position_key: str | None = None
    unit_or_currency: str | None = None
    cash_basis: Literal["trade_date", "settled"] = "trade_date"
    external_cost_basis_method: Literal["WAC", "FIFO", "SPECIFIC_ID"] | None = None


@dataclass(frozen=True)
class ReconciliationOutput:
    id: UUID
    run_id: UUID
    portfolio_id: UUID
    account_id: UUID | None
    import_id: UUID | None
    instrument_id: UUID | None
    statement_date: date
    as_of_date: date
    reconciliation_scope: str
    source_side: str
    tolerance_policy_version: str
    external_position_key: str | None
    run_key_sha256: str
    is_legacy_backfill: bool
    ledger_value: Decimal | None
    external_value: Decimal | None
    difference: Decimal | None
    tolerance_used: Decimal
    unit_or_currency: str | None
    status: str
    resolution_txn_id: UUID | None
    resolution_notes: str | None
    resolved_at: datetime | None
    methodology_difference: str | None = None
    fx_status: str | None = None
    folio_verification_status: str | None = None


@dataclass(frozen=True)
class CasReconciliationResult:
    run_id: UUID
    import_id: UUID
    source_type: str
    statement_date: date
    tolerance_policy_version: str
    mapping_fingerprint: str
    created_count: int
    reused_count: int
    preserved_resolved_count: int
    counts_by_scope: dict[str, int]
    counts_by_status: dict[str, int]
    records: list[ReconciliationOutput]


def compute_reconciliation_run_key(
    *,
    user_id: UUID,
    portfolio_id: UUID,
    account_id: UUID | None,
    source_side: str,
    import_id: UUID | None,
    statement_date: date,
    as_of_date: date,
    reconciliation_scope: str,
    instrument_id: UUID | None,
    external_position_key: str | None,
    unit_or_currency: str | None,
    tolerance_policy_version: str = "v1",
) -> str:
    """Compute the deterministic 64-char SHA-256 run key per spec §5.1."""
    raw = "|".join(
        [
            str(user_id),
            str(portfolio_id),
            str(account_id) if account_id else "",
            source_side,
            str(import_id) if import_id else "",
            statement_date.isoformat(),
            as_of_date.isoformat(),
            reconciliation_scope,
            str(instrument_id) if instrument_id else "",
            external_position_key or "",
            unit_or_currency or "",
            tolerance_policy_version,
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def select_tolerance(
    *,
    source_side: str,
    reconciliation_scope: str,
    asset_group: str | None,
    unit_or_currency: str | None,
    external_value: Decimal | None,
    tolerance_policy_version: str = "v1",
) -> Decimal:
    """Select source-, asset-class-, currency-, and scope-specific tolerance."""
    if tolerance_policy_version != "v1":
        raise InvalidFinancialValueError(
            f"Unsupported tolerance_policy_version {tolerance_policy_version!r}."
        )
    if reconciliation_scope in {"MISSING_IN_LEDGER", "MISSING_IN_EXTERNAL", "FOLIO_MISMATCH"}:
        return _ZERO_12
    if source_side == "manual_check":
        return _ZERO_12
    if reconciliation_scope == "HOLDING_QTY":
        if asset_group == "mutual_fund":
            return Decimal("0.001000000000")
        if asset_group == "crypto":
            return Decimal("0.000000010000")
        return _ZERO_12
    if reconciliation_scope == "CASH_BALANCE":
        return Decimal("0.010000000000")
    if reconciliation_scope == "COST_BASIS":
        floor_unit = (
            Decimal("1.000000000000")
            if (unit_or_currency or "").upper() == "INR"
            else Decimal("0.010000000000")
        )
        pct = (
            (abs(external_value) * Decimal("0.001")).quantize(_TOLERANCE_QUANT)
            if external_value is not None
            else _ZERO_12
        )
        return max(floor_unit, pct)
    raise InvalidFinancialValueError(f"Unsupported reconciliation_scope {reconciliation_scope!r}.")


def classify_reconciliation_status(
    *,
    reconciliation_scope: str,
    ledger_value: Decimal | None,
    external_value: Decimal | None,
    tolerance: Decimal,
) -> tuple[Decimal | None, str]:
    if reconciliation_scope in {"MISSING_IN_LEDGER", "MISSING_IN_EXTERNAL", "FOLIO_MISMATCH"}:
        diff = (
            (external_value - ledger_value).quantize(_TOLERANCE_QUANT)
            if external_value is not None and ledger_value is not None
            else None
        )
        return diff, "DISCREPANCY_OPEN"
    if ledger_value is None or external_value is None:
        return None, "DISCREPANCY_OPEN"
    diff = (external_value - ledger_value).quantize(_TOLERANCE_QUANT)
    abs_diff = abs(diff)
    if abs_diff == Decimal("0"):
        return diff, "MATCHED"
    if abs_diff <= tolerance:
        return diff, "WITHIN_TOLERANCE"
    return diff, "DISCREPANCY_OPEN"


def _to_output(
    rec: ReconciliationRecord,
    *,
    methodology_difference: str | None = None,
    fx_status: str | None = None,
    folio_verification_status: str | None = None,
) -> ReconciliationOutput:
    return ReconciliationOutput(
        id=rec.id,
        run_id=rec.run_id,
        portfolio_id=rec.portfolio_id,
        account_id=rec.account_id,
        import_id=rec.import_id,
        instrument_id=rec.instrument_id,
        statement_date=rec.statement_date,
        as_of_date=rec.as_of_date,
        reconciliation_scope=rec.reconciliation_scope,
        source_side=rec.source_side,
        tolerance_policy_version=rec.tolerance_policy_version,
        external_position_key=rec.external_position_key,
        run_key_sha256=rec.run_key_sha256,
        is_legacy_backfill=rec.is_legacy_backfill,
        ledger_value=rec.ledger_value,
        external_value=rec.external_value,
        difference=rec.difference,
        tolerance_used=rec.tolerance_used,
        unit_or_currency=rec.unit_or_currency,
        status=rec.status,
        resolution_txn_id=rec.resolution_txn_id,
        resolution_notes=rec.resolution_notes,
        resolved_at=rec.resolved_at,
        methodology_difference=(
            methodology_difference
            if methodology_difference is not None
            else rec.methodology_difference
        ),
        fx_status=fx_status if fx_status is not None else rec.fx_status,
        folio_verification_status=(
            folio_verification_status
            if folio_verification_status is not None
            else rec.folio_verification_status
        ),
    )


class ReconciliationService:
    """3-way reconciliation engine and constrained discrepancy resolution."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._port_repo = PortfolioRepository(db)
        self._acct_repo = AccountRepository(db)
        self._repo = IngestionRepository(db)
        self._posting = PostingService(db)
        self._val_svc = PortfolioValuationService(db)

    async def _get_asset_group(self, instrument_id: UUID | None) -> str | None:
        if instrument_id is None:
            return None
        stmt = (
            select(AssetCategory.asset_group)
            .join(FinancialInstrument, FinancialInstrument.category_id == AssetCategory.id)
            .where(FinancialInstrument.id == instrument_id)
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def _get_latest_snapshots(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID | None,
        instrument_id: UUID,
        as_of_date: date,
    ) -> list[PositionSnapshot]:
        stmt = select(PositionSnapshot).where(
            PositionSnapshot.user_id == user_id,
            PositionSnapshot.portfolio_id == portfolio_id,
            PositionSnapshot.instrument_id == instrument_id,
            PositionSnapshot.as_of_date <= as_of_date,
        )
        if account_id is not None:
            stmt = stmt.where(PositionSnapshot.account_id == account_id)
        stmt = stmt.order_by(
            PositionSnapshot.account_id.asc(),
            PositionSnapshot.as_of_date.desc(),
        )
        rows = list((await self._db.execute(stmt)).scalars().all())
        latest_by_acct: dict[UUID, PositionSnapshot] = {}
        for row in rows:
            if row.account_id not in latest_by_acct:
                latest_by_acct[row.account_id] = row
        return list(latest_by_acct.values())

    async def _get_as_of_holding_qty(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID | None,
        instrument_id: UUID | None,
        as_of_date: date,
    ) -> Decimal:
        if instrument_id is None:
            return _ZERO_12
        snaps = await self._get_latest_snapshots(
            user_id=user_id,
            portfolio_id=portfolio_id,
            account_id=account_id,
            instrument_id=instrument_id,
            as_of_date=as_of_date,
        )
        return sum((s.quantity for s in snaps), Decimal("0")).quantize(_TOLERANCE_QUANT)

    async def _get_as_of_cost_basis(
        self,
        *,
        user_id: UUID,
        portfolio: Portfolio,
        account_id: UUID | None,
        instrument_id: UUID | None,
        as_of_date: date,
        target_currency: str | None,
    ) -> tuple[Decimal | None, str | None]:
        if instrument_id is None:
            return _ZERO_12, None
        inst = await self._db.get(FinancialInstrument, instrument_id)
        if inst is None:
            return None, "MISSING_INSTRUMENT"
        snaps = await self._get_latest_snapshots(
            user_id=user_id,
            portfolio_id=portfolio.id,
            account_id=account_id,
            instrument_id=instrument_id,
            as_of_date=as_of_date,
        )
        if not snaps:
            return _ZERO_12, None

        dest_ccy = (target_currency or inst.currency).upper()
        if dest_ccy == inst.currency:
            total_native = sum((s.cost_basis_native for s in snaps), Decimal("0"))
            return total_native.quantize(_TOLERANCE_QUANT), None
        if dest_ccy == portfolio.base_currency:
            total_base = sum((s.cost_basis_base for s in snaps), Decimal("0"))
            return total_base.quantize(_TOLERANCE_QUANT), None

        as_of_ts = datetime(
            as_of_date.year, as_of_date.month, as_of_date.day, 23, 59, 59, tzinfo=timezone.utc
        )
        direct_fx, inverse_fx = await self._val_svc._find_fx_pair_candidates(
            from_currency=inst.currency,
            to_currency=dest_ccy,
            valuation_date=as_of_date,
            as_of_ts=as_of_ts,
        )
        resolved = resolve_fx_rate(
            from_currency=inst.currency,
            to_currency=dest_ccy,
            direct=direct_fx,
            inverse=inverse_fx,
            valuation_date=as_of_date,
            as_of_ts=as_of_ts,
            valuation_mode="daily_snapshot",
        )
        if resolved.rate_used is None:
            return None, "MISSING_FX"
        total_native = sum((s.cost_basis_native for s in snaps), Decimal("0"))
        return (total_native * resolved.rate_used).quantize(_TOLERANCE_QUANT), None

    def _as_of_posted_txn_filter(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        as_of_date: date,
    ):
        """Shared historical filter: non-reversals by trade_date, reversals by effective_at."""
        end_of_as_of_utc = datetime(
            as_of_date.year,
            as_of_date.month,
            as_of_date.day,
            23,
            59,
            59,
            999999,
            tzinfo=timezone.utc,
        )
        return and_(
            Transaction.user_id == user_id,
            Transaction.portfolio_id == portfolio_id,
            Transaction.status == "posted",
            or_(
                and_(
                    Transaction.is_reversal.is_(False),
                    Transaction.trade_date <= as_of_date,
                ),
                and_(
                    Transaction.is_reversal.is_(True),
                    Transaction.effective_at <= end_of_as_of_utc,
                ),
            ),
        )

    async def _get_cash_balance_value(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID | None,
        currency: str | None,
        as_of_date: date,
        cash_basis: str,
    ) -> Decimal | None:
        if not currency:
            return None
        stmt = (
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (TransactionEntry.direction == "DEBIT", TransactionEntry.amount),
                            else_=-TransactionEntry.amount,
                        )
                    ),
                    Decimal("0"),
                )
            )
            .join(Transaction, TransactionEntry.transaction_id == Transaction.id)
            .where(
                self._as_of_posted_txn_filter(
                    user_id=user_id, portfolio_id=portfolio_id, as_of_date=as_of_date
                ),
                TransactionEntry.entry_account_type == "CASH",
                TransactionEntry.currency == currency.upper(),
            )
        )
        if account_id is not None:
            stmt = stmt.where(Transaction.account_id == account_id)
        if cash_basis == "settled":
            stmt = stmt.where(
                Transaction.settlement_status != "UNCONFIRMED",
                or_(
                    Transaction.settlement_date.is_(None),
                    Transaction.settlement_date <= as_of_date,
                ),
            )
        bal = (await self._db.execute(stmt)).scalar_one()
        return Decimal(bal).quantize(_TOLERANCE_QUANT)

    async def run_reconciliation(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        items: list[ExternalReconciliationInput],
        tolerance_policy_version: str = "v1",
    ) -> list[ReconciliationOutput]:
        portfolio = await self._port_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")

        await self._port_repo.acquire_portfolio_lock(portfolio_id=portfolio.id)
        run_id = uuid4()
        outputs: list[ReconciliationOutput] = []
        methodology_notes: list[str] = []

        for item in items:
            acct = None
            if item.account_id is not None:
                acct = await self._acct_repo.get_by_id(
                    user_id=user_id, portfolio_id=portfolio.id, account_id=item.account_id
                )
                if acct is None:
                    raise NotFoundError("Account not found in portfolio.")
            if item.import_id is not None:
                imp = await self._repo.get_import_by_id(
                    user_id=user_id, portfolio_id=portfolio.id, import_id=item.import_id
                )
                if imp is None:
                    raise NotFoundError("Import not found in portfolio.")

            as_of_date = item.statement_date
            run_key = compute_reconciliation_run_key(
                user_id=user_id,
                portfolio_id=portfolio.id,
                account_id=item.account_id,
                source_side=item.source_side,
                import_id=item.import_id,
                statement_date=item.statement_date,
                as_of_date=as_of_date,
                reconciliation_scope=item.reconciliation_scope,
                instrument_id=item.instrument_id,
                external_position_key=item.external_position_key,
                unit_or_currency=item.unit_or_currency,
                tolerance_policy_version=tolerance_policy_version,
            )

            existing = await self._repo.get_reconciliation_by_run_key(
                portfolio_id=portfolio.id, run_key_sha256=run_key
            )
            if existing is not None and existing.status in _RESOLVED_STATUSES:
                outputs.append(_to_output(existing))
                continue

            asset_group = await self._get_asset_group(item.instrument_id)
            ext_val = (
                item.external_value.quantize(_TOLERANCE_QUANT)
                if item.external_value is not None
                else None
            )
            fx_status: str | None = None
            methodology_diff: str | None = None
            folio_status: str | None = None

            if item.reconciliation_scope == "HOLDING_QTY":
                ledger_val: Decimal | None = await self._get_as_of_holding_qty(
                    user_id=user_id,
                    portfolio_id=portfolio.id,
                    account_id=item.account_id,
                    instrument_id=item.instrument_id,
                    as_of_date=as_of_date,
                )
            elif item.reconciliation_scope == "COST_BASIS":
                ledger_val, fx_status = await self._get_as_of_cost_basis(
                    user_id=user_id,
                    portfolio=portfolio,
                    account_id=item.account_id,
                    instrument_id=item.instrument_id,
                    as_of_date=as_of_date,
                    target_currency=item.unit_or_currency,
                )
                if item.external_cost_basis_method is not None:
                    ledger_method = (
                        "WAC"
                        if portfolio.cost_basis_method == "weighted_average"
                        else portfolio.cost_basis_method.upper()
                    )
                    if item.external_cost_basis_method != ledger_method:
                        methodology_diff = (
                            f"{item.external_cost_basis_method}_VS_{ledger_method}"
                        )
                        methodology_notes.append(methodology_diff)
            elif item.reconciliation_scope == "CASH_BALANCE":
                ledger_val = await self._get_cash_balance_value(
                    user_id=user_id,
                    portfolio_id=portfolio.id,
                    account_id=item.account_id,
                    currency=item.unit_or_currency,
                    as_of_date=as_of_date,
                    cash_basis=item.cash_basis,
                )
            elif item.reconciliation_scope == "MISSING_IN_LEDGER":
                ledger_val = _ZERO_12
            elif item.reconciliation_scope == "MISSING_IN_EXTERNAL":
                if item.instrument_id is not None:
                    ledger_val = await self._get_as_of_holding_qty(
                        user_id=user_id,
                        portfolio_id=portfolio.id,
                        account_id=item.account_id,
                        instrument_id=item.instrument_id,
                        as_of_date=as_of_date,
                    )
                elif item.unit_or_currency and len(item.unit_or_currency.strip()) == 3:
                    ledger_val = await self._get_cash_balance_value(
                        user_id=user_id,
                        portfolio_id=portfolio.id,
                        account_id=item.account_id,
                        currency=item.unit_or_currency,
                        as_of_date=as_of_date,
                        cash_basis=item.cash_basis,
                    )
                else:
                    ledger_val = None
                if ext_val is None and ledger_val is not None:
                    ext_val = _ZERO_12
            elif item.reconciliation_scope == "FOLIO_MISMATCH":
                ledger_val = (
                    await self._get_as_of_holding_qty(
                        user_id=user_id,
                        portfolio_id=portfolio.id,
                        account_id=item.account_id,
                        instrument_id=item.instrument_id,
                        as_of_date=as_of_date,
                    )
                    if item.instrument_id is not None
                    else None
                )
                internal_folio = None
                internal_folio_sha256 = None
                if acct is not None:
                    meta = acct.metadata_json or {}
                    internal_folio = meta.get("folio")
                    internal_folio_sha256 = meta.get("folio_sha256")
                if not item.external_position_key or (
                    not internal_folio and not internal_folio_sha256
                ):
                    folio_status = "UNVERIFIED"
                elif internal_folio:
                    folio_status = (
                        "MATCHED"
                        if str(internal_folio).strip().upper()
                        == item.external_position_key.strip().upper()
                        else "MISMATCH"
                    )
                else:
                    ext_hash = hashlib.sha256(
                        item.external_position_key.strip().upper().encode("utf-8")
                    ).hexdigest()
                    folio_status = (
                        "MATCHED"
                        if ext_hash == str(internal_folio_sha256).strip().lower()
                        else "MISMATCH"
                    )
            else:
                ledger_val = None

            tol = select_tolerance(
                source_side=item.source_side,
                reconciliation_scope=item.reconciliation_scope,
                asset_group=asset_group,
                unit_or_currency=item.unit_or_currency,
                external_value=ext_val,
                tolerance_policy_version=tolerance_policy_version,
            )
            diff, status = classify_reconciliation_status(
                reconciliation_scope=item.reconciliation_scope,
                ledger_value=ledger_val,
                external_value=ext_val,
                tolerance=tol,
            )

            if existing is not None:
                existing.run_id = run_id
                existing.ledger_value = ledger_val
                existing.external_value = ext_val
                existing.difference = diff
                existing.tolerance_used = tol
                existing.status = status
                existing.methodology_difference = methodology_diff
                existing.fx_status = fx_status
                existing.folio_verification_status = folio_status
                saved = existing
            else:
                rec = ReconciliationRecord(
                    user_id=user_id,
                    portfolio_id=portfolio.id,
                    account_id=item.account_id,
                    import_id=item.import_id,
                    instrument_id=item.instrument_id,
                    run_id=run_id,
                    statement_date=item.statement_date,
                    as_of_date=as_of_date,
                    reconciliation_scope=item.reconciliation_scope,
                    source_side=item.source_side,
                    tolerance_policy_version=tolerance_policy_version,
                    external_position_key=item.external_position_key,
                    run_key_sha256=run_key,
                    is_legacy_backfill=False,
                    ledger_value=ledger_val,
                    external_value=ext_val,
                    difference=diff,
                    tolerance_used=tol,
                    unit_or_currency=item.unit_or_currency,
                    status=status,
                    methodology_difference=methodology_diff,
                    fx_status=fx_status,
                    folio_verification_status=folio_status,
                )
                saved = await self._repo.add_reconciliation_record(rec)

            outputs.append(
                _to_output(
                    saved,
                    methodology_difference=methodology_diff,
                    fx_status=fx_status,
                    folio_verification_status=folio_status,
                )
            )

        await append_audit_event(
            self._db,
            event_type="reconciliation_run_completed",
            actor_type="user",
            actor_id=user_id,
            resource_type="reconciliation_run",
            resource_id=str(run_id),
            action_metadata={
                "portfolio_id": str(portfolio.id),
                "record_count": len(outputs),
                "tolerance_policy_version": tolerance_policy_version,
                "methodology_differences": methodology_notes,
            },
        )
        await self._db.flush()
        return outputs

    async def resolve_discrepancy(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        record_id: UUID,
        resolution_status: Literal[
            "ACCEPTED_VARIANCE", "RESOLVED_BY_IMPORT", "RESOLVED_BY_ADJUSTMENT"
        ],
        resolution_notes: str | None = None,
        resolution_txn_id: UUID | None = None,
        adjustment_account_id: UUID | None = None,
        adjustment_amount: Decimal | None = None,
        adjustment_currency: str | None = None,
        adjustment_direction: Literal["INCREASE", "DECREASE"] = "INCREASE",
    ) -> ReconciliationOutput:
        portfolio = await self._port_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")

        await self._port_repo.acquire_portfolio_lock(portfolio_id=portfolio.id)
        rec = await self._repo.get_reconciliation_for_update(
            user_id=user_id, portfolio_id=portfolio.id, record_id=record_id
        )
        if rec is None:
            raise NotFoundError("ReconciliationRecord not found.")

        if rec.status in _RESOLVED_STATUSES:
            raise ConflictError(
                f"ReconciliationRecord {rec.id} is already resolved ({rec.status})."
            )

        now_utc = datetime.now(timezone.utc)

        if resolution_status == "ACCEPTED_VARIANCE":
            if not resolution_notes or len(resolution_notes.strip()) < 3:
                raise InvalidFinancialValueError(
                    "ACCEPTED_VARIANCE requires resolution_notes (min 3 characters)."
                )
            rec.status = "ACCEPTED_VARIANCE"
            rec.resolution_notes = resolution_notes.strip()
            rec.resolved_at = now_utc

        elif resolution_status == "RESOLVED_BY_IMPORT":
            if resolution_txn_id is None:
                raise InvalidFinancialValueError(
                    "RESOLVED_BY_IMPORT requires resolution_txn_id."
                )
            rev = aliased(Transaction)
            stmt = select(Transaction).where(
                Transaction.id == resolution_txn_id,
                Transaction.user_id == user_id,
                Transaction.portfolio_id == portfolio.id,
                Transaction.status == "posted",
                Transaction.is_reversal.is_(False),
                ~exists().where(rev.reverses_txn_id == Transaction.id),
            )
            if rec.account_id is not None:
                stmt = stmt.where(Transaction.account_id == rec.account_id)
            txn = (await self._db.execute(stmt)).scalar_one_or_none()
            if txn is None:
                raise InvalidFinancialValueError(
                    "resolution_txn_id must reference a non-reversed posted transaction in the same scope."
                )
            rec.status = "RESOLVED_BY_IMPORT"
            rec.resolution_txn_id = txn.id
            rec.resolution_notes = resolution_notes.strip() if resolution_notes else None
            rec.resolved_at = now_utc

        elif resolution_status == "RESOLVED_BY_ADJUSTMENT":
            if not resolution_notes or len(resolution_notes.strip()) < 3:
                raise InvalidFinancialValueError(
                    "RESOLVED_BY_ADJUSTMENT requires resolution_notes (min 3 characters)."
                )
            target_account_id = rec.account_id or adjustment_account_id
            if target_account_id is None:
                raise InvalidFinancialValueError(
                    "account_id is required to post a reconciliation adjustment."
                )
            if adjustment_amount is None or adjustment_amount <= Decimal("0"):
                raise InvalidFinancialValueError(
                    "adjustment_amount must be positive."
                )
            ccy = (adjustment_currency or rec.unit_or_currency or portfolio.base_currency).upper()
            adj_idemp_key = hashlib.sha256(f"recon-adj:{rec.id}".encode("utf-8")).hexdigest()

            if rec.reconciliation_scope == "HOLDING_QTY":
                if rec.instrument_id is None:
                    raise InvalidFinancialValueError(
                        "instrument_id is required for HOLDING_QTY adjustment."
                    )
                qty_val = quantize_qty(adjustment_amount)
                unit_val = Decimal("1")
                amt_val = quantize_fiat(qty_val * unit_val)
                pos_dir = (
                    EntryDirection.DEBIT
                    if adjustment_direction == "INCREASE"
                    else EntryDirection.CREDIT
                )
                susp_dir = (
                    EntryDirection.CREDIT
                    if adjustment_direction == "INCREASE"
                    else EntryDirection.DEBIT
                )
                legs = (
                    JournalLegInput(
                        entry_account_type=EntryAccountType.ASSET_POSITION,
                        direction=pos_dir,
                        amount=amt_val,
                        currency=ccy,
                        instrument_id=rec.instrument_id,
                        quantity=qty_val,
                        unit_price=unit_val,
                    ),
                    JournalLegInput(
                        entry_account_type=EntryAccountType.ADJUSTMENT_SUSPENSE,
                        direction=susp_dir,
                        amount=amt_val,
                        currency=ccy,
                    ),
                )
            else:
                amt_val = quantize_fiat(adjustment_amount)
                cash_dir = (
                    EntryDirection.DEBIT
                    if adjustment_direction == "INCREASE"
                    else EntryDirection.CREDIT
                )
                susp_dir = (
                    EntryDirection.CREDIT
                    if adjustment_direction == "INCREASE"
                    else EntryDirection.DEBIT
                )
                legs = (
                    JournalLegInput(
                        entry_account_type=EntryAccountType.CASH,
                        direction=cash_dir,
                        amount=amt_val,
                        currency=ccy,
                    ),
                    JournalLegInput(
                        entry_account_type=EntryAccountType.ADJUSTMENT_SUSPENSE,
                        direction=susp_dir,
                        amount=amt_val,
                        currency=ccy,
                    ),
                )

            posted = await self._posting.post_transaction(
                PostTransactionCommand(
                    user_id=user_id,
                    portfolio_id=portfolio.id,
                    account_id=target_account_id,
                    txn_type=TxnType.ADJUSTMENT,
                    trade_date=rec.as_of_date,
                    settlement_date=rec.as_of_date,
                    settlement_status=SettlementStatus.CONFIRMED,
                    effective_at=now_utc,
                    currency=ccy,
                    gross_amount=amt_val,
                    net_amount=amt_val,
                    source_type=SourceType.ADJUSTMENT,
                    idempotency_key=adj_idemp_key,
                    notes=resolution_notes.strip(),
                    legs=legs,
                )
            )
            rec.status = "RESOLVED_BY_ADJUSTMENT"
            rec.resolution_txn_id = posted.transaction_id
            rec.resolution_notes = resolution_notes.strip()
            rec.resolved_at = now_utc

        await append_audit_event(
            self._db,
            event_type="reconciliation_resolved",
            actor_type="user",
            actor_id=user_id,
            resource_type="reconciliation_record",
            resource_id=str(rec.id),
            action_metadata={
                "status": rec.status,
                "resolution_txn_id": str(rec.resolution_txn_id) if rec.resolution_txn_id else None,
            },
        )
        await self._db.flush()
        return _to_output(rec)

    async def list_records(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        status: str | None = None,
        reconciliation_scope: str | None = None,
        run_id: UUID | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ReconciliationOutput]:
        portfolio = await self._port_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")
        rows = await self._repo.list_reconciliation_records(
            user_id=user_id,
            portfolio_id=portfolio.id,
            status=status,
            reconciliation_scope=reconciliation_scope,
            run_id=run_id,
            limit=limit,
            offset=offset,
        )
        return [_to_output(r) for r in rows]

    async def _get_reconstructed_account_holdings(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID,
        as_of_date: date,
    ) -> dict[UUID, Decimal]:
        """Reconstruct per-instrument unit holdings from posted ASSET_POSITION entries.

        Posted corporate actions (SPLIT, BONUS, MERGER, DEMERGER) write balanced
        ASSET_POSITION TransactionEntry rows via PostingService, so summing these
        entries captures ordinary trades, transfers, reversals, and corporate actions
        exactly once.
        """
        stmt = (
            select(
                TransactionEntry.instrument_id,
                func.coalesce(
                    func.sum(
                        case(
                            (TransactionEntry.direction == "DEBIT", TransactionEntry.quantity),
                            else_=-TransactionEntry.quantity,
                        )
                    ),
                    Decimal("0"),
                ),
            )
            .join(Transaction, TransactionEntry.transaction_id == Transaction.id)
            .where(
                self._as_of_posted_txn_filter(
                    user_id=user_id, portfolio_id=portfolio_id, as_of_date=as_of_date
                ),
                Transaction.account_id == account_id,
                TransactionEntry.entry_account_type == "ASSET_POSITION",
                TransactionEntry.instrument_id.is_not(None),
            )
            .group_by(TransactionEntry.instrument_id)
        )
        rows = (await self._db.execute(stmt)).all()
        holdings: dict[UUID, Decimal] = {}
        for inst_id, raw_qty in rows:
            if inst_id is None:
                continue
            qty = Decimal(raw_qty).quantize(_TOLERANCE_QUANT)
            if qty != Decimal("0"):
                holdings[inst_id] = qty
        return holdings

    async def _get_verified_cas_cost_basis(
        self,
        *,
        user_id: UUID,
        portfolio: Portfolio,
        account_id: UUID,
        instrument_id: UUID,
        statement_date: date,
        reconstructed_qty: Decimal,
        target_currency: str | None,
    ) -> tuple[Decimal | None, str | None]:
        """Verify PositionSnapshot freshness/completeness as of statement_date before reading cost basis."""
        snaps = await self._get_latest_snapshots(
            user_id=user_id,
            portfolio_id=portfolio.id,
            account_id=account_id,
            instrument_id=instrument_id,
            as_of_date=statement_date,
        )
        if not snaps:
            if reconstructed_qty > Decimal("0"):
                raise MissingPositionSnapshotError(
                    "No PositionSnapshot exists on or before statement_date for cost-basis comparison."
                )
            return _ZERO_12, None

        snap = snaps[0]
        if snap.as_of_date < statement_date:
            snap_end_utc = datetime(
                snap.as_of_date.year,
                snap.as_of_date.month,
                snap.as_of_date.day,
                23,
                59,
                59,
                999999,
                tzinfo=timezone.utc,
            )
            stmt_end_utc = datetime(
                statement_date.year,
                statement_date.month,
                statement_date.day,
                23,
                59,
                59,
                999999,
                tzinfo=timezone.utc,
            )
            txn_activity = (
                await self._db.execute(
                    select(Transaction.id)
                    .join(TransactionEntry, TransactionEntry.transaction_id == Transaction.id)
                    .where(
                        Transaction.user_id == user_id,
                        Transaction.portfolio_id == portfolio.id,
                        Transaction.account_id == account_id,
                        Transaction.status == "posted",
                        TransactionEntry.instrument_id == instrument_id,
                        or_(
                            and_(
                                Transaction.is_reversal.is_(False),
                                Transaction.trade_date > snap.as_of_date,
                                Transaction.trade_date <= statement_date,
                            ),
                            and_(
                                Transaction.is_reversal.is_(True),
                                Transaction.effective_at > snap_end_utc,
                                Transaction.effective_at <= stmt_end_utc,
                            ),
                        ),
                    )
                    .limit(1)
                )
            ).first()
            if txn_activity is not None:
                raise MissingPositionSnapshotError(
                    "PositionSnapshot is stale relative to posted transactions between snapshot date and statement_date."
                )

            ca_activity = (
                await self._db.execute(
                    select(CorporateActionApplication.id)
                    .where(
                        CorporateActionApplication.user_id == user_id,
                        CorporateActionApplication.portfolio_id == portfolio.id,
                        CorporateActionApplication.account_id == account_id,
                        or_(
                            and_(
                                CorporateActionApplication.applied_at.is_not(None),
                                CorporateActionApplication.applied_at > snap_end_utc,
                                CorporateActionApplication.applied_at <= stmt_end_utc,
                            ),
                            CorporateActionApplication.application_status.notin_(
                                ["APPLIED", "REVERSED", "CANCELLED"]
                            ),
                        ),
                    )
                    .limit(1)
                )
            ).first()
            if ca_activity is not None:
                raise MissingPositionSnapshotError(
                    "PositionSnapshot is stale or incomplete due to corporate-action activity before statement_date."
                )

        return await self._get_as_of_cost_basis(
            user_id=user_id,
            portfolio=portfolio,
            account_id=account_id,
            instrument_id=instrument_id,
            as_of_date=statement_date,
            target_currency=target_currency,
        )

    @staticmethod
    def _is_masked_folio_ref(folio_ref: str) -> bool:
        s = folio_ref.strip()
        if "*" in s:
            return True
        return bool(re.search(r"x{2,}", s, re.IGNORECASE))

    @staticmethod
    def _verify_account_folio_match(
        *, acct: Account, folio_ref: str | None, ext_key: str | None
    ) -> str:
        """Compare CAS folio against Account.metadata_json without guessing.

        Masked folio references (containing ``*`` or ``XX+``) always remain
        ``UNVERIFIED`` unless matched via the deterministic ``external_position_key``.
        """
        meta = acct.metadata_json or {}
        internal_folio = meta.get("folio")
        internal_sha = meta.get("folio_sha256")
        if not internal_folio and not internal_sha:
            return "UNVERIFIED"

        if ext_key:
            ext_norm = ext_key.strip().upper()
            if internal_folio and str(internal_folio).strip().upper() == ext_norm:
                return "VERIFIED"
            if internal_sha:
                ext_hash = hashlib.sha256(ext_norm.encode("utf-8")).hexdigest()
                if ext_hash == str(internal_sha).strip().lower():
                    return "VERIFIED"

        if not folio_ref or ReconciliationService._is_masked_folio_ref(folio_ref):
            return "UNVERIFIED"

        candidate = folio_ref.strip().upper()
        if internal_folio:
            return (
                "VERIFIED"
                if str(internal_folio).strip().upper() == candidate
                else "MISMATCH"
            )
        cand_hash = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
        return "VERIFIED" if cand_hash == str(internal_sha).strip().lower() else "MISMATCH"

    async def reconcile_cas_import(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        import_id: UUID,
        tolerance_policy_version: str = "v1",
        include_cost_basis: bool = False,
        folio_account_map: dict[str, UUID] | None = None,
    ) -> CasReconciliationResult:
        """Observational CAS-to-Ledger 3-way reconciliation from validated CAS holding snapshots."""
        if tolerance_policy_version != "v1":
            raise InvalidFinancialValueError(
                f"Unsupported tolerance_policy_version {tolerance_policy_version!r}."
            )

        portfolio = await self._port_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")

        await self._port_repo.acquire_portfolio_lock(portfolio_id=portfolio.id)

        imp = await self._repo.get_import_by_id(
            user_id=user_id, portfolio_id=portfolio.id, import_id=import_id
        )
        if imp is None:
            raise NotFoundError("ExternalImport not found.")
        if imp.source_type not in _CAS_SOURCES:
            raise InvalidFinancialValueError(
                f"Import {imp.id} has source_type {imp.source_type!r}; expected a CAS PDF import."
            )
        if imp.status not in {"VALIDATED", "COMMITTED"}:
            raise ConflictError(
                f"Import {imp.id} in status {imp.status!r} must be VALIDATED or COMMITTED before reconciliation."
            )

        raw_map = folio_account_map or {}
        norm_map: dict[str, UUID] = {}
        mapped_accounts: dict[UUID, Account] = {}
        for k, acct_uuid in raw_map.items():
            clean_k = k.strip()
            if not clean_k:
                raise InvalidFinancialValueError(
                    "folio_account_map keys cannot be blank or whitespace."
                )
            if clean_k in norm_map and norm_map[clean_k] != acct_uuid:
                raise InvalidFinancialValueError(
                    f"Conflicting folio_account_map entries for key {clean_k!r}."
                )
            acct_obj = await self._acct_repo.get_by_id(
                user_id=user_id, portfolio_id=portfolio.id, account_id=acct_uuid
            )
            if acct_obj is None:
                raise NotFoundError(f"Mapped account {acct_uuid} not found in portfolio.")
            norm_map[clean_k] = acct_uuid
            mapped_accounts[acct_uuid] = acct_obj

        batch_acct: Account | None = None
        if imp.account_id is not None:
            batch_acct = await self._acct_repo.get_by_id(
                user_id=user_id, portfolio_id=portfolio.id, account_id=imp.account_id
            )
            if batch_acct is None:
                raise NotFoundError("Import account_id not found in portfolio.")

        rec_rows = list(
            (
                await self._db.execute(
                    select(ImportRecord)
                    .where(
                        ImportRecord.import_id == imp.id,
                        ImportRecord.user_id == user_id,
                        ImportRecord.portfolio_id == portfolio.id,
                        ImportRecord.record_kind == "holding_snapshot",
                    )
                    .order_by(ImportRecord.row_number.asc())
                )
            )
            .scalars()
            .all()
        )

        eligible_snapshots: list[dict[str, object]] = []
        distinct_dates: set[date] = set()
        for rec in rec_rows:
            norm = rec.normalized_json or {}
            if rec.status != "VALID":
                err_codes = {
                    str(e.get("code", "")) for e in (rec.validation_errors_json or [])
                }
                if not (
                    rec.status == "INVALID"
                    and err_codes <= {"UNRESOLVED_INSTRUMENT", "AMBIGUOUS_INSTRUMENT"}
                    and norm.get("statement_date")
                    and norm.get("closing_units") is not None
                ):
                    continue
            stmt_date_str = norm.get("statement_date")
            if not stmt_date_str:
                raise InvalidFinancialValueError(
                    f"Holding snapshot row {rec.row_number} is missing statement_date."
                )
            stmt_d = date.fromisoformat(str(stmt_date_str))
            distinct_dates.add(stmt_d)
            eligible_snapshots.append({"record": rec, "norm": norm, "statement_date": stmt_d})

        if len(distinct_dates) > 1:
            raise InvalidFinancialValueError(
                "CAS import contains multiple statement dates; mixed-date batches cannot be reconciled as a single run."
            )
        if not distinct_dates:
            raise InvalidFinancialValueError(
                "CAS import contains no eligible holding_snapshot rows with a valid statement_date."
            )

        statement_date = next(iter(distinct_dates))
        if imp.statement_to is not None and imp.statement_to != statement_date:
            raise InvalidFinancialValueError(
                "CAS ExternalImport.statement_to disagrees with holding_snapshot statement_date."
            )

        mapping_fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "batch_account_id": str(imp.account_id) if imp.account_id else None,
                    "folio_account_map": {k: str(v) for k, v in sorted(norm_map.items())},
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        prior_audits = list(
            (
                await self._db.execute(
                    select(AuditEvent).where(
                        AuditEvent.event_type == "cas_reconciliation_completed",
                        AuditEvent.resource_type == "external_import",
                        AuditEvent.resource_id == str(imp.id),
                    )
                )
            )
            .scalars()
            .all()
        )
        for pa in prior_audits:
            meta = pa.action_metadata or {}
            if (
                meta.get("statement_date") == statement_date.isoformat()
                and meta.get("tolerance_policy_version") == tolerance_policy_version
                and meta.get("mapping_fingerprint") != mapping_fingerprint
            ):
                raise ConflictError(
                    "CAS import was previously reconciled for this statement_date with a different folio mapping."
                )

        # Pre-check collisions across folio_account_map and multi-folio single-account conflicts.
        distinct_batch_folios: set[str] = set()
        for entry in eligible_snapshots:
            norm = entry["norm"]  # type: ignore[assignment]
            ext_key = norm.get("external_position_key")
            folio_ref = norm.get("folio_number") or norm.get("depository_account_ref")
            if folio_ref:
                distinct_batch_folios.add(str(folio_ref))
            if (
                imp.account_id is None
                and ext_key in norm_map
                and folio_ref
                and folio_ref in norm_map
                and norm_map[str(ext_key)] != norm_map[str(folio_ref)]
            ):
                raise InvalidFinancialValueError(
                    "Conflicting folio_account_map targets for external_position_key and folio reference."
                )

        run_id = uuid4()
        outputs: list[ReconciliationOutput] = []
        created_count = 0
        reused_count = 0
        preserved_resolved_count = 0
        verified_accounts: set[UUID] = set()
        cas_instruments_by_verified_account: dict[UUID, set[UUID]] = {}
        holdings_cache: dict[UUID, dict[UUID, Decimal]] = {}

        async def _persist_or_reuse(
            *,
            account_id: UUID | None,
            scope: str,
            instrument_id: UUID | None,
            ext_key: str | None,
            unit_or_currency: str | None,
            ledger_val: Decimal | None,
            ext_val: Decimal | None,
            folio_status: str | None,
            methodology_diff: str | None = None,
            fx_status: str | None = None,
        ) -> None:
            nonlocal created_count, reused_count, preserved_resolved_count
            run_key = compute_reconciliation_run_key(
                user_id=user_id,
                portfolio_id=portfolio.id,
                account_id=account_id,
                source_side=imp.source_type,
                import_id=imp.id,
                statement_date=statement_date,
                as_of_date=statement_date,
                reconciliation_scope=scope,
                instrument_id=instrument_id,
                external_position_key=ext_key,
                unit_or_currency=unit_or_currency,
                tolerance_policy_version=tolerance_policy_version,
            )
            existing = await self._repo.get_reconciliation_by_run_key(
                portfolio_id=portfolio.id, run_key_sha256=run_key
            )
            if existing is not None:
                if existing.status in _RESOLVED_STATUSES:
                    preserved_resolved_count += 1
                else:
                    reused_count += 1
                outputs.append(_to_output(existing))
                return

            asset_group = await self._get_asset_group(instrument_id)
            tol = select_tolerance(
                source_side=imp.source_type,
                reconciliation_scope=scope,
                asset_group=asset_group,
                unit_or_currency=unit_or_currency,
                external_value=ext_val,
                tolerance_policy_version=tolerance_policy_version,
            )
            diff, status = classify_reconciliation_status(
                reconciliation_scope=scope,
                ledger_value=ledger_val,
                external_value=ext_val,
                tolerance=tol,
            )
            rec_model = ReconciliationRecord(
                user_id=user_id,
                portfolio_id=portfolio.id,
                account_id=account_id,
                import_id=imp.id,
                instrument_id=instrument_id,
                run_id=run_id,
                statement_date=statement_date,
                as_of_date=statement_date,
                reconciliation_scope=scope,
                source_side=imp.source_type,
                tolerance_policy_version=tolerance_policy_version,
                external_position_key=ext_key,
                run_key_sha256=run_key,
                is_legacy_backfill=False,
                ledger_value=ledger_val,
                external_value=ext_val,
                difference=diff,
                tolerance_used=tol,
                unit_or_currency=unit_or_currency,
                status=status,
                methodology_difference=methodology_diff,
                fx_status=fx_status,
                folio_verification_status=folio_status,
            )
            saved = await self._repo.add_reconciliation_record(rec_model)
            created_count += 1
            outputs.append(
                _to_output(
                    saved,
                    methodology_difference=methodology_diff,
                    fx_status=fx_status,
                    folio_verification_status=folio_status,
                )
            )

        for entry in eligible_snapshots:
            norm = entry["norm"]  # type: ignore[assignment]
            ext_key = str(norm.get("external_position_key") or f"row:{norm.get('row_number')}")
            folio_ref = norm.get("folio_number") or norm.get("depository_account_ref")
            inst_id = UUID(str(norm["instrument_id"])) if norm.get("instrument_id") else None
            closing_units = Decimal(str(norm["closing_units"])).quantize(_TOLERANCE_QUANT)
            currency = str(norm.get("currency") or "INR").upper()

            target_acct_id: UUID | None = None
            folio_status = "UNVERIFIED"
            is_folio_conflict = False

            if imp.account_id is not None and batch_acct is not None:
                if len(distinct_batch_folios) > 1:
                    is_folio_conflict = True
                    folio_status = "UNVERIFIED"
                else:
                    match_status = self._verify_account_folio_match(
                        acct=batch_acct,
                        folio_ref=str(folio_ref) if folio_ref else None,
                        ext_key=ext_key,
                    )
                    if match_status == "MISMATCH":
                        is_folio_conflict = True
                        folio_status = "MISMATCH"
                    elif match_status == "VERIFIED":
                        target_acct_id = batch_acct.id
                        folio_status = "VERIFIED"
                        verified_accounts.add(batch_acct.id)
                    else:
                        target_acct_id = batch_acct.id
                        folio_status = "UNVERIFIED"
            else:
                mapped_id = norm_map.get(ext_key) or (
                    norm_map.get(str(folio_ref)) if folio_ref else None
                )
                if mapped_id is None:
                    is_folio_conflict = True
                    folio_status = "UNVERIFIED"
                else:
                    mapped_acct = mapped_accounts[mapped_id]
                    match_status = self._verify_account_folio_match(
                        acct=mapped_acct,
                        folio_ref=str(folio_ref) if folio_ref else None,
                        ext_key=ext_key,
                    )
                    if match_status == "MISMATCH":
                        is_folio_conflict = True
                        folio_status = "MISMATCH"
                    else:
                        target_acct_id = mapped_acct.id
                        folio_status = "VERIFIED"
                        verified_accounts.add(mapped_acct.id)

            if is_folio_conflict or target_acct_id is None:
                await _persist_or_reuse(
                    account_id=target_acct_id,
                    scope="FOLIO_MISMATCH",
                    instrument_id=inst_id,
                    ext_key=ext_key,
                    unit_or_currency="UNITS",
                    ledger_val=None,
                    ext_val=closing_units,
                    folio_status=folio_status,
                )
                continue

            if inst_id is None:
                if closing_units > Decimal("0"):
                    await _persist_or_reuse(
                        account_id=target_acct_id,
                        scope="MISSING_IN_LEDGER",
                        instrument_id=None,
                        ext_key=ext_key,
                        unit_or_currency="UNITS",
                        ledger_val=_ZERO_12,
                        ext_val=closing_units,
                        folio_status=folio_status,
                    )
                continue

            if folio_status == "VERIFIED":
                cas_instruments_by_verified_account.setdefault(target_acct_id, set()).add(
                    inst_id
                )

            if target_acct_id not in holdings_cache:
                holdings_cache[target_acct_id] = await self._get_reconstructed_account_holdings(
                    user_id=user_id,
                    portfolio_id=portfolio.id,
                    account_id=target_acct_id,
                    as_of_date=statement_date,
                )
            ledger_qty = holdings_cache[target_acct_id].get(inst_id, _ZERO_12)

            if ledger_qty == Decimal("0") and closing_units > Decimal("0"):
                await _persist_or_reuse(
                    account_id=target_acct_id,
                    scope="MISSING_IN_LEDGER",
                    instrument_id=inst_id,
                    ext_key=ext_key,
                    unit_or_currency="UNITS",
                    ledger_val=_ZERO_12,
                    ext_val=closing_units,
                    folio_status=folio_status,
                )
            else:
                await _persist_or_reuse(
                    account_id=target_acct_id,
                    scope="HOLDING_QTY",
                    instrument_id=inst_id,
                    ext_key=ext_key,
                    unit_or_currency="UNITS",
                    ledger_val=ledger_qty,
                    ext_val=closing_units,
                    folio_status=folio_status,
                )

            if include_cost_basis and norm.get("cost_basis") is not None:
                ext_cost = Decimal(str(norm["cost_basis"])).quantize(_TOLERANCE_QUANT)
                ledger_cost, fx_status = await self._get_verified_cas_cost_basis(
                    user_id=user_id,
                    portfolio=portfolio,
                    account_id=target_acct_id,
                    instrument_id=inst_id,
                    statement_date=statement_date,
                    reconstructed_qty=ledger_qty,
                    target_currency=currency,
                )
                ledger_method = (
                    "WAC"
                    if portfolio.cost_basis_method == "weighted_average"
                    else portfolio.cost_basis_method.upper()
                )
                await _persist_or_reuse(
                    account_id=target_acct_id,
                    scope="COST_BASIS",
                    instrument_id=inst_id,
                    ext_key=ext_key,
                    unit_or_currency=currency,
                    ledger_val=ledger_cost,
                    ext_val=ext_cost,
                    folio_status=folio_status,
                    methodology_diff=f"CAS_FIFO_VS_{ledger_method}" if ledger_method != "FIFO" else None,
                    fx_status=fx_status,
                )

        # Reverse check: MISSING_IN_EXTERNAL only for accounts with VERIFIED folio coverage.
        for acct_id in sorted(verified_accounts, key=str):
            if acct_id not in holdings_cache:
                holdings_cache[acct_id] = await self._get_reconstructed_account_holdings(
                    user_id=user_id,
                    portfolio_id=portfolio.id,
                    account_id=acct_id,
                    as_of_date=statement_date,
                )
            covered_insts = cas_instruments_by_verified_account.get(acct_id, set())
            for inst_id, ledger_qty in sorted(
                holdings_cache[acct_id].items(), key=lambda kv: str(kv[0])
            ):
                if ledger_qty > Decimal("0") and inst_id not in covered_insts:
                    await _persist_or_reuse(
                        account_id=acct_id,
                        scope="MISSING_IN_EXTERNAL",
                        instrument_id=inst_id,
                        ext_key=None,
                        unit_or_currency="UNITS",
                        ledger_val=ledger_qty,
                        ext_val=_ZERO_12,
                        folio_status="VERIFIED",
                    )

        counts_by_scope: dict[str, int] = {}
        counts_by_status: dict[str, int] = {}
        for out in outputs:
            counts_by_scope[out.reconciliation_scope] = (
                counts_by_scope.get(out.reconciliation_scope, 0) + 1
            )
            counts_by_status[out.status] = counts_by_status.get(out.status, 0) + 1

        await append_audit_event(
            self._db,
            event_type="cas_reconciliation_completed",
            actor_type="user",
            actor_id=user_id,
            resource_type="external_import",
            resource_id=str(imp.id),
            action_metadata={
                "import_id": str(imp.id),
                "source_type": imp.source_type,
                "statement_date": statement_date.isoformat(),
                "tolerance_policy_version": tolerance_policy_version,
                "mapping_fingerprint": mapping_fingerprint,
                "run_id": str(run_id),
                "created_count": created_count,
                "reused_count": reused_count,
                "preserved_resolved_count": preserved_resolved_count,
                "counts_by_scope": counts_by_scope,
                "counts_by_status": counts_by_status,
            },
        )
        await self._db.flush()
        return CasReconciliationResult(
            run_id=run_id,
            import_id=imp.id,
            source_type=imp.source_type,
            statement_date=statement_date,
            tolerance_policy_version=tolerance_policy_version,
            mapping_fingerprint=mapping_fingerprint,
            created_count=created_count,
            reused_count=reused_count,
            preserved_resolved_count=preserved_resolved_count,
            counts_by_scope=counts_by_scope,
            counts_by_status=counts_by_status,
            records=outputs,
        )
