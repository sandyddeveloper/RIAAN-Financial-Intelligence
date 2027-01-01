"""Phase A1.2 Rev 1 — Deterministic Ordinary FIFO Tax-Lot Replay Engine.

Replays immutable ledger transactions (acquisitions, unit reinvestments, transfers,
and disposals) into derived ``tax_lots`` and ``tax_lot_disposals`` per
``(account_id, folio_key, instrument_id)``.
Preserves existing WAC performance accounting, valuation, and reconciliation untouched.
Corporate-action FIFO replay is deferred to Phase A1.3.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.accounting.errors import InsufficientPositionError, InvalidFinancialValueError
from app.accounting.repositories.containers import PortfolioRepository
from app.accounting.tax_rules import (
    SUPPORTED_TAX_RULE_VERSIONS,
    TAX_DISCLAIMER,
    TaxAssetClass,
    classify_indian_capital_gain,
    compute_sec_112a_unit_cost_base,
)
from app.core.audit import append_audit_event
from app.core.exceptions import NotFoundError
from app.db.models.accounting import (
    Account,
    AssetCategory,
    CorporateAction,
    CorporateActionApplication,
    FinancialInstrument,
    TaxLot,
    TaxLotDisposal,
    TaxLotEvidence,
    TaxLotRebuildRun,
    Transaction,
    TransactionEntry,
)

_QTY_QUANT = Decimal("0.000000000001")
_COST_QUANT = Decimal("0.0000000001")
_FIAT_QUANT = Decimal("0.000001")
_ZERO = Decimal("0")


@dataclass(frozen=True)
class Sec112AEvidence:
    """Explicit statutory/STT eligibility confirmation & provenance for Sec 112A."""

    eligible: bool
    fmv_2018_01_31_base: Decimal | None
    provenance_note: str
    evidence_source: str = "manual_confirmation"


@dataclass(frozen=True)
class _TransferredLotSlice:
    lot_origin: str
    acquired_date: date
    holding_period_start_date: date
    qty: Decimal
    unit_cost_native: Decimal
    unit_cost_base: Decimal
    fmv_2018_01_31_base: Decimal | None
    sec_112a_eligible: bool
    sec_112a_provenance: str | None
    opening_txn_id: UUID | None


@dataclass(frozen=True)
class TaxLotRebuildResult:
    rebuild_run_id: UUID
    portfolio_id: UUID
    tax_rule_version: str
    jurisdiction: str
    lot_count: int
    disposal_count: int
    open_lot_count: int
    computed_at: datetime
    sec_112a_provenance: list[dict[str, Any]]
    ca_review_flags: list[dict[str, Any]]
    disclaimer: str = TAX_DISCLAIMER


def extract_folio_key(account: Account) -> str:
    """Extract normalized folio/sub-account key so unrelated folios never mix."""
    meta = account.metadata_json or {}
    raw_folio = meta.get("folio")
    if raw_folio is None:
        return ""
    return str(raw_folio).strip().upper()[:64]


def resolve_tax_asset_class(
    *,
    category: AssetCategory,
    instrument: FinancialInstrument,
) -> TaxAssetClass:
    """Map instrument & category metadata to an Indian tax asset class conservatively."""
    meta = instrument.metadata_json or {}
    explicit = meta.get("tax_asset_class")
    if isinstance(explicit, str) and explicit in {
        "listed_in_equity",
        "equity_mf",
        "equity_etf",
        "debt_mf",
        "specified_debt_mf_50aa",
        "global_equity",
        "unlisted_equity",
        "gold_etf",
        "crypto_vda",
        "unknown",
    }:
        return explicit  # type: ignore[return-value]

    group = category.asset_group
    country = (instrument.country_code or "").upper()
    if group == "crypto":
        return "crypto_vda"
    if group == "equity":
        if country in {"", "IN"} and instrument.currency == "INR":
            if meta.get("is_listed") is False:
                return "unlisted_equity"
            return "listed_in_equity"
        return "global_equity"
    if group == "mutual_fund":
        if meta.get("sec_50aa_specified") is True:
            return "specified_debt_mf_50aa"
        if meta.get("mf_category") == "debt":
            return "debt_mf"
        if meta.get("mf_category") == "equity":
            return "equity_mf"
        # Do NOT infer equity_mf from country alone; ambiguous MFs require explicit evidence.
        return "unknown"
    if group == "etf":
        if meta.get("etf_underlying") == "gold":
            return "gold_etf"
        if country in {"", "IN"} and instrument.currency == "INR":
            return "equity_etf"
        return "global_equity"
    return "unknown"


class TaxLotReplayService:
    """Deterministic FIFO tax-lot replay over immutable ledger transactions."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._port_repo = PortfolioRepository(db)

    async def _upsert_and_load_evidence(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        new_evidence: dict[UUID, Sec112AEvidence],
    ) -> dict[UUID, TaxLotEvidence]:
        existing_rows = list(
            (
                await self._db.execute(
                    select(TaxLotEvidence).where(
                        TaxLotEvidence.user_id == user_id,
                        TaxLotEvidence.portfolio_id == portfolio_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        by_txn: dict[UUID, TaxLotEvidence] = {r.opening_txn_id: r for r in existing_rows}

        for txn_id, ev in new_evidence.items():
            row = by_txn.get(txn_id)
            if row is not None:
                row.sec_112a_eligible = ev.eligible
                row.fmv_2018_01_31_base = ev.fmv_2018_01_31_base
                row.provenance_note = ev.provenance_note
                row.evidence_source = ev.evidence_source[:64]
            else:
                row = TaxLotEvidence(
                    user_id=user_id,
                    portfolio_id=portfolio_id,
                    opening_txn_id=txn_id,
                    sec_112a_eligible=ev.eligible,
                    fmv_2018_01_31_base=ev.fmv_2018_01_31_base,
                    provenance_note=ev.provenance_note,
                    evidence_source=ev.evidence_source[:64],
                )
                self._db.add(row)
                by_txn[txn_id] = row
        await self._db.flush()
        return by_txn

    async def rebuild_portfolio_tax_lots(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        tax_rule_version: str = "in_2025_v1",
        trigger_reason: str = "manual_rebuild",
        sec_112a_evidence_by_txn: dict[UUID, Sec112AEvidence] | None = None,
    ) -> TaxLotRebuildResult:
        if tax_rule_version not in SUPPORTED_TAX_RULE_VERSIONS:
            raise InvalidFinancialValueError(
                f"Unsupported tax_rule_version {tax_rule_version!r}."
            )

        portfolio = await self._port_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")

        await self._port_repo.acquire_portfolio_lock(portfolio_id=portfolio.id)
        now_utc = datetime.now(timezone.utc)

        evidence_by_txn = await self._upsert_and_load_evidence(
            user_id=user_id,
            portfolio_id=portfolio.id,
            new_evidence=sec_112a_evidence_by_txn or {},
        )

        # Delete existing derived tax-lot projection atomically inside current transaction.
        # Durable tax_lot_evidence rows are preserved across rebuilds.
        await self._db.execute(
            delete(TaxLotDisposal).where(
                TaxLotDisposal.user_id == user_id,
                TaxLotDisposal.portfolio_id == portfolio.id,
            )
        )
        await self._db.execute(
            delete(TaxLot).where(
                TaxLot.user_id == user_id,
                TaxLot.portfolio_id == portfolio.id,
            )
        )

        run_row = TaxLotRebuildRun(
            user_id=user_id,
            portfolio_id=portfolio.id,
            tax_rule_version=tax_rule_version,
            jurisdiction="IN",
            trigger_reason=trigger_reason[:64],
            status="RUNNING",
            lot_count=0,
            disposal_count=0,
            computed_at=now_utc,
        )
        self._db.add(run_row)
        await self._db.flush()

        rev_alias = aliased(Transaction)
        has_reversal = exists(
            select(rev_alias.id).where(rev_alias.reverses_txn_id == Transaction.id)
        )
        txns = list(
            (
                await self._db.execute(
                    select(Transaction)
                    .where(
                        Transaction.user_id == user_id,
                        Transaction.portfolio_id == portfolio.id,
                        Transaction.is_reversal.is_(False),
                        ~has_reversal,
                    )
                    .order_by(
                        Transaction.trade_date.asc(),
                        Transaction.sequence_no.asc(),
                        Transaction.id.asc(),
                    )
                )
            )
            .scalars()
            .all()
        )

        txn_ids = [t.id for t in txns]
        entries_by_txn: dict[UUID, list[TransactionEntry]] = {tid: [] for tid in txn_ids}
        if txn_ids:
            all_entries = (
                await self._db.execute(
                    select(TransactionEntry)
                    .where(TransactionEntry.transaction_id.in_(txn_ids))
                    .order_by(TransactionEntry.line_no.asc(), TransactionEntry.id.asc())
                )
            ).scalars().all()
            for entry in all_entries:
                entries_by_txn[entry.transaction_id].append(entry)

        accounts = {
            a.id: a
            for a in (
                await self._db.execute(
                    select(Account).where(
                        Account.user_id == user_id,
                        Account.portfolio_id == portfolio.id,
                    )
                )
            )
            .scalars()
            .all()
        }

        inst_ids = {
            e.instrument_id
            for elist in entries_by_txn.values()
            for e in elist
            if e.instrument_id is not None
        }
        instruments: dict[UUID, FinancialInstrument] = {}
        categories: dict[UUID, AssetCategory] = {}
        if inst_ids:
            inst_rows = (
                await self._db.execute(
                    select(FinancialInstrument).where(FinancialInstrument.id.in_(inst_ids))
                )
            ).scalars().all()
            instruments = {i.id: i for i in inst_rows}
            cat_ids = {i.category_id for i in inst_rows}
            if cat_ids:
                cat_rows = (
                    await self._db.execute(
                        select(AssetCategory).where(AssetCategory.id.in_(cat_ids))
                    )
                ).scalars().all()
                categories = {c.id: c for c in cat_rows}

        ca_ids = {t.corporate_action_id for t in txns if t.corporate_action_id is not None}
        ca_app_ids = {
            t.corporate_action_application_id
            for t in txns
            if t.corporate_action_application_id is not None
        }
        corporate_actions: dict[UUID, CorporateAction] = {}
        ca_apps: dict[UUID, CorporateActionApplication] = {}
        if ca_ids:
            ca_rows = (
                await self._db.execute(
                    select(CorporateAction).where(CorporateAction.id.in_(ca_ids))
                )
            ).scalars().all()
            corporate_actions = {c.id: c for c in ca_rows}
        if ca_app_ids:
            app_rows = (
                await self._db.execute(
                    select(CorporateActionApplication).where(
                        CorporateActionApplication.id.in_(ca_app_ids)
                    )
                )
            ).scalars().all()
            ca_apps = {a.id: a for a in app_rows}

        queues: dict[tuple[UUID, str, UUID], list[TaxLot]] = {}
        pending_transfers: dict[tuple[UUID, UUID], list[_TransferredLotSlice]] = {}
        created_lots: list[TaxLot] = []
        created_disposals: list[TaxLotDisposal] = []
        sec_112a_provenance: list[dict[str, Any]] = []
        external_transfers_out: list[dict[str, Any]] = []
        ca_review_flags: list[dict[str, Any]] = []

        for txn in txns:
            acct = accounts[txn.account_id]
            folio_key = extract_folio_key(acct)
            t_entries = entries_by_txn.get(txn.id, [])
            asset_entries = [
                e
                for e in t_entries
                if e.entry_account_type == "ASSET_POSITION"
                and e.instrument_id is not None
                and e.quantity is not None
                and e.quantity > _ZERO
            ]

            # 0. Explicit Corporate-Action FIFO replay (Phase A1.3).
            if txn.corporate_action_id is not None and txn.txn_type != "SELL":
                ca = corporate_actions.get(txn.corporate_action_id)
                if ca is None:
                    raise InvalidFinancialValueError(
                        f"Missing CorporateAction {txn.corporate_action_id} for txn {txn.id}."
                    )
                ca_app = (
                    ca_apps.get(txn.corporate_action_application_id)
                    if txn.corporate_action_application_id is not None
                    else None
                )
                if ca.action_type == "BONUS" and txn.txn_type == "BONUS":
                    allot_date = ca.allotment_date or txn.trade_date
                    for entry in asset_entries:
                        if entry.direction != "DEBIT" or entry.instrument_id is None:
                            continue
                        qty = Decimal(entry.quantity).quantize(_QTY_QUANT)
                        lot = TaxLot(
                            id=uuid4(),
                            user_id=user_id,
                            portfolio_id=portfolio.id,
                            account_id=acct.id,
                            folio_key=folio_key,
                            instrument_id=entry.instrument_id,
                            opening_txn_id=txn.id,
                            source_ca_app_id=txn.corporate_action_application_id,
                            rebuild_run_id=run_row.id,
                            lot_origin="BONUS",
                            acquired_date=allot_date,
                            holding_period_start_date=allot_date,
                            original_qty=qty,
                            remaining_qty=qty,
                            unit_cost_native=_ZERO.quantize(_COST_QUANT),
                            unit_cost_base=_ZERO.quantize(_COST_QUANT),
                            fmv_2018_01_31_base=None,
                            sec_112a_eligible=False,
                            sec_112a_provenance=None,
                            tax_rule_version=tax_rule_version,
                            jurisdiction="IN",
                            is_closed=False,
                            computed_at=now_utc,
                        )
                        self._db.add(lot)
                        created_lots.append(lot)
                        queues.setdefault(
                            (acct.id, folio_key, entry.instrument_id), []
                        ).append(lot)
                    continue

                if ca.action_type in {"SPLIT", "REVERSE_SPLIT"} and txn.txn_type == "SPLIT":
                    if (
                        ca.ratio_numerator is None
                        or ca.ratio_denominator is None
                        or ca.ratio_denominator <= _ZERO
                    ):
                        raise InvalidFinancialValueError(
                            f"SPLIT/REVERSE_SPLIT {ca.id} missing valid ratio."
                        )
                    ratio = Decimal(ca.ratio_numerator) / Decimal(ca.ratio_denominator)
                    pool = queues.get((acct.id, folio_key, ca.instrument_id), [])
                    for lot in pool:
                        if lot.is_closed or lot.remaining_qty <= _ZERO:
                            continue
                        lot.original_qty = (lot.original_qty * ratio).quantize(_QTY_QUANT)
                        lot.remaining_qty = (lot.remaining_qty * ratio).quantize(_QTY_QUANT)
                        lot.unit_cost_native = (lot.unit_cost_native / ratio).quantize(_COST_QUANT)
                        lot.unit_cost_base = (lot.unit_cost_base / ratio).quantize(_COST_QUANT)
                        if lot.fmv_2018_01_31_base is not None:
                            lot.fmv_2018_01_31_base = (
                                lot.fmv_2018_01_31_base / ratio
                            ).quantize(_COST_QUANT)
                    if (
                        ca_app is not None
                        and ca.cash_in_lieu_policy == "flag_manual_review"
                        and ca_app.fractional_qty_residual is not None
                        and ca_app.fractional_qty_residual > _ZERO
                    ):
                        ca_review_flags.append(
                            {
                                "corporate_action_id": str(ca.id),
                                "ca_app_id": str(ca_app.id),
                                "flag": "FRACTIONAL_MANUAL_REVIEW",
                                "fractional_qty_residual": str(ca_app.fractional_qty_residual),
                            }
                        )
                    continue

                if (
                    ca.action_type == "DEMERGER"
                    and txn.txn_type == "MERGER"
                    and txn.txn_subtype == "demerger_spin_off"
                ):
                    if ca.target_instrument_id is None or ca.cost_allocation_ratio is None:
                        raise InvalidFinancialValueError(
                            f"DEMERGER {ca.id} missing target_instrument_id or cost_allocation_ratio."
                        )
                    alloc_ratio = Decimal(ca.cost_allocation_ratio)
                    retain_ratio = Decimal("1") - alloc_ratio
                    debit_target = next(
                        (
                            e
                            for e in asset_entries
                            if e.direction == "DEBIT"
                            and e.instrument_id == ca.target_instrument_id
                        ),
                        None,
                    )
                    if debit_target is None or debit_target.quantity is None:
                        raise InvalidFinancialValueError(
                            f"DEMERGER txn {txn.id} missing target DEBIT entry."
                        )
                    target_total_qty = Decimal(debit_target.quantity).quantize(_QTY_QUANT)
                    parent_pool = [
                        lot
                        for lot in queues.get((acct.id, folio_key, ca.instrument_id), [])
                        if not lot.is_closed and lot.remaining_qty > _ZERO
                    ]
                    parent_total_qty = sum((lot.remaining_qty for lot in parent_pool), _ZERO)
                    if parent_total_qty <= _ZERO:
                        raise InsufficientPositionError(
                            f"DEMERGER {ca.id} has zero open parent units."
                        )
                    allocated_target_qty = _ZERO
                    for p_idx, p_lot in enumerate(parent_pool):
                        p_cost_native_total = p_lot.remaining_qty * p_lot.unit_cost_native
                        p_cost_base_total = p_lot.remaining_qty * p_lot.unit_cost_base
                        p_fmv_total = (
                            p_lot.remaining_qty * p_lot.fmv_2018_01_31_base
                            if p_lot.fmv_2018_01_31_base is not None
                            else None
                        )
                        p_lot.unit_cost_native = (p_lot.unit_cost_native * retain_ratio).quantize(
                            _COST_QUANT
                        )
                        p_lot.unit_cost_base = (p_lot.unit_cost_base * retain_ratio).quantize(
                            _COST_QUANT
                        )
                        if p_lot.fmv_2018_01_31_base is not None:
                            p_lot.fmv_2018_01_31_base = (
                                p_lot.fmv_2018_01_31_base * retain_ratio
                            ).quantize(_COST_QUANT)
                        if p_idx == len(parent_pool) - 1:
                            t_qty = (target_total_qty - allocated_target_qty).quantize(_QTY_QUANT)
                        else:
                            t_qty = (
                                target_total_qty * (p_lot.remaining_qty / parent_total_qty)
                            ).quantize(_QTY_QUANT)
                            allocated_target_qty += t_qty
                        if t_qty > _ZERO:
                            t_lot = TaxLot(
                                id=uuid4(),
                                user_id=user_id,
                                portfolio_id=portfolio.id,
                                account_id=acct.id,
                                folio_key=folio_key,
                                instrument_id=ca.target_instrument_id,
                                opening_txn_id=txn.id,
                                source_ca_app_id=txn.corporate_action_application_id,
                                rebuild_run_id=run_row.id,
                                lot_origin="DEMERGER",
                                acquired_date=p_lot.acquired_date,
                                holding_period_start_date=p_lot.holding_period_start_date,
                                original_qty=t_qty,
                                remaining_qty=t_qty,
                                unit_cost_native=(
                                    (p_cost_native_total * alloc_ratio) / t_qty
                                ).quantize(_COST_QUANT),
                                unit_cost_base=(
                                    (p_cost_base_total * alloc_ratio) / t_qty
                                ).quantize(_COST_QUANT),
                                fmv_2018_01_31_base=(
                                    ((p_fmv_total * alloc_ratio) / t_qty).quantize(_COST_QUANT)
                                    if p_fmv_total is not None
                                    else None
                                ),
                                sec_112a_eligible=p_lot.sec_112a_eligible,
                                sec_112a_provenance=p_lot.sec_112a_provenance,
                                tax_rule_version=tax_rule_version,
                                jurisdiction="IN",
                                is_closed=False,
                                computed_at=now_utc,
                            )
                            self._db.add(t_lot)
                            created_lots.append(t_lot)
                            queues.setdefault(
                                (acct.id, folio_key, ca.target_instrument_id), []
                            ).append(t_lot)
                    continue

                if (
                    ca.action_type == "MERGER"
                    and txn.txn_type == "MERGER"
                    and txn.txn_subtype == "merger_in"
                ):
                    if ca.target_instrument_id is None:
                        raise InvalidFinancialValueError(
                            f"MERGER {ca.id} missing target_instrument_id."
                        )
                    debit_target = next(
                        (
                            e
                            for e in asset_entries
                            if e.direction == "DEBIT"
                            and e.instrument_id == ca.target_instrument_id
                        ),
                        None,
                    )
                    if debit_target is None or debit_target.quantity is None:
                        raise InvalidFinancialValueError(
                            f"MERGER txn {txn.id} missing target DEBIT entry."
                        )
                    target_total_qty = Decimal(debit_target.quantity).quantize(_QTY_QUANT)
                    parent_pool = [
                        lot
                        for lot in queues.get((acct.id, folio_key, ca.instrument_id), [])
                        if not lot.is_closed and lot.remaining_qty > _ZERO
                    ]
                    parent_total_qty = sum((lot.remaining_qty for lot in parent_pool), _ZERO)
                    if parent_total_qty <= _ZERO:
                        raise InsufficientPositionError(
                            f"MERGER {ca.id} has zero open parent units."
                        )
                    allocated_target_qty = _ZERO
                    for p_idx, p_lot in enumerate(parent_pool):
                        p_orig_qty = p_lot.remaining_qty
                        p_cost_native_total = p_orig_qty * p_lot.unit_cost_native
                        p_cost_base_total = p_orig_qty * p_lot.unit_cost_base
                        p_lot.remaining_qty = _ZERO.quantize(_QTY_QUANT)
                        p_lot.is_closed = True
                        if p_idx == len(parent_pool) - 1:
                            t_qty = (target_total_qty - allocated_target_qty).quantize(_QTY_QUANT)
                        else:
                            t_qty = (
                                target_total_qty * (p_orig_qty / parent_total_qty)
                            ).quantize(_QTY_QUANT)
                            allocated_target_qty += t_qty
                        if t_qty > _ZERO:
                            t_lot = TaxLot(
                                id=uuid4(),
                                user_id=user_id,
                                portfolio_id=portfolio.id,
                                account_id=acct.id,
                                folio_key=folio_key,
                                instrument_id=ca.target_instrument_id,
                                opening_txn_id=txn.id,
                                source_ca_app_id=txn.corporate_action_application_id,
                                rebuild_run_id=run_row.id,
                                lot_origin="MERGER",
                                acquired_date=p_lot.acquired_date,
                                holding_period_start_date=p_lot.holding_period_start_date,
                                original_qty=t_qty,
                                remaining_qty=t_qty,
                                unit_cost_native=(p_cost_native_total / t_qty).quantize(
                                    _COST_QUANT
                                ),
                                unit_cost_base=(p_cost_base_total / t_qty).quantize(_COST_QUANT),
                                fmv_2018_01_31_base=(
                                    ((p_lot.fmv_2018_01_31_base * p_orig_qty) / t_qty).quantize(
                                        _COST_QUANT
                                    )
                                    if p_lot.fmv_2018_01_31_base is not None
                                    else None
                                ),
                                sec_112a_eligible=p_lot.sec_112a_eligible,
                                sec_112a_provenance=p_lot.sec_112a_provenance,
                                tax_rule_version=tax_rule_version,
                                jurisdiction="IN",
                                is_closed=False,
                                computed_at=now_utc,
                            )
                            self._db.add(t_lot)
                            created_lots.append(t_lot)
                            queues.setdefault(
                                (acct.id, folio_key, ca.target_instrument_id), []
                            ).append(t_lot)
                    if ca.cash_per_unit is not None and ca.cash_per_unit > _ZERO:
                        ca_review_flags.append(
                            {
                                "corporate_action_id": str(ca.id),
                                "ca_app_id": str(txn.corporate_action_application_id),
                                "flag": "MERGER_CASH_BOOT_REVIEW",
                            }
                        )
                    continue

                if ca.action_type == "RIGHTS_ISSUE" and txn.txn_type == "BUY":
                    for entry in asset_entries:
                        if entry.direction != "DEBIT" or entry.instrument_id is None:
                            continue
                        qty = Decimal(entry.quantity).quantize(_QTY_QUANT)
                        unit_cost_native = (Decimal(entry.amount) / qty).quantize(_COST_QUANT)
                        unit_cost_base = (Decimal(entry.base_amount) / qty).quantize(_COST_QUANT)
                        lot = TaxLot(
                            id=uuid4(),
                            user_id=user_id,
                            portfolio_id=portfolio.id,
                            account_id=acct.id,
                            folio_key=folio_key,
                            instrument_id=entry.instrument_id,
                            opening_txn_id=txn.id,
                            source_ca_app_id=txn.corporate_action_application_id,
                            rebuild_run_id=run_row.id,
                            lot_origin="RIGHTS",
                            acquired_date=txn.trade_date,
                            holding_period_start_date=txn.trade_date,
                            original_qty=qty,
                            remaining_qty=qty,
                            unit_cost_native=unit_cost_native,
                            unit_cost_base=unit_cost_base,
                            fmv_2018_01_31_base=None,
                            sec_112a_eligible=False,
                            sec_112a_provenance=None,
                            tax_rule_version=tax_rule_version,
                            jurisdiction="IN",
                            is_closed=False,
                            computed_at=now_utc,
                        )
                        self._db.add(lot)
                        created_lots.append(lot)
                        queues.setdefault(
                            (acct.id, folio_key, entry.instrument_id), []
                        ).append(lot)
                    continue

                if ca.action_type in {"DIVIDEND", "DIVIDEND_REINVEST"} and txn.txn_type in {
                    "DIVIDEND",
                    "REINVESTMENT",
                }:
                    pass  # Handled by ordinary DIVIDEND/REINVESTMENT path below with source_ca_app_id
                else:
                    raise InvalidFinancialValueError(
                        f"Unsupported corporate-action tax treatment: action_type={ca.action_type!r}, "
                        f"txn_type={txn.txn_type!r}, txn_subtype={txn.txn_subtype!r}."
                    )

            # 1. TRANSFER_OUT: either explicit EXTERNAL_TRANSFER_OUT or correlated internal transfer.
            if txn.txn_type == "TRANSFER_OUT":
                is_external_out = txn.txn_subtype == "EXTERNAL_TRANSFER_OUT"
                if not is_external_out and txn.correlation_id is None:
                    raise InvalidFinancialValueError(
                        f"Uncorrelated TRANSFER_OUT transaction {txn.id} rejected: "
                        "matching correlation_id is required to preserve tax-lot continuity."
                    )
                for entry in asset_entries:
                    if entry.direction != "CREDIT" or entry.instrument_id is None:
                        continue
                    qty_needed = Decimal(entry.quantity).quantize(_QTY_QUANT)
                    pool = queues.get((acct.id, folio_key, entry.instrument_id), [])
                    available = sum(
                        (lot.remaining_qty for lot in pool if not lot.is_closed), _ZERO
                    )
                    if available < qty_needed:
                        raise InsufficientPositionError(
                            f"Oversell/over-transfer detected for instrument={entry.instrument_id} "
                            f"account={acct.id} folio={folio_key!r}: "
                            f"requested={qty_needed}, available={available}."
                        )
                    rem = qty_needed
                    for lot in pool:
                        if lot.is_closed or lot.remaining_qty <= _ZERO:
                            continue
                        take = min(lot.remaining_qty, rem)
                        lot.remaining_qty = (lot.remaining_qty - take).quantize(_QTY_QUANT)
                        if lot.remaining_qty == _ZERO:
                            lot.is_closed = True
                        if is_external_out:
                            external_transfers_out.append(
                                {
                                    "txn_id": str(txn.id),
                                    "tax_lot_id": str(lot.id),
                                    "account_id": str(acct.id),
                                    "instrument_id": str(entry.instrument_id),
                                    "lot_origin": lot.lot_origin,
                                    "opening_txn_id": (
                                        str(lot.opening_txn_id)
                                        if lot.opening_txn_id is not None
                                        else None
                                    ),
                                    "qty": str(take),
                                    "acquired_date": lot.acquired_date.isoformat(),
                                    "holding_period_start_date": (
                                        lot.holding_period_start_date.isoformat()
                                    ),
                                    "unit_cost_native": str(lot.unit_cost_native),
                                    "unit_cost_base": str(lot.unit_cost_base),
                                    "fmv_2018_01_31_base": (
                                        str(lot.fmv_2018_01_31_base)
                                        if lot.fmv_2018_01_31_base is not None
                                        else None
                                    ),
                                    "sec_112a_eligible": lot.sec_112a_eligible,
                                    "sec_112a_provenance": lot.sec_112a_provenance,
                                }
                            )
                        else:
                            assert txn.correlation_id is not None
                            transferred = _TransferredLotSlice(
                                lot_origin=lot.lot_origin,
                                acquired_date=lot.acquired_date,
                                holding_period_start_date=lot.holding_period_start_date,
                                qty=take,
                                unit_cost_native=lot.unit_cost_native,
                                unit_cost_base=lot.unit_cost_base,
                                fmv_2018_01_31_base=lot.fmv_2018_01_31_base,
                                sec_112a_eligible=lot.sec_112a_eligible,
                                sec_112a_provenance=lot.sec_112a_provenance,
                                opening_txn_id=lot.opening_txn_id,
                            )
                            pending_transfers.setdefault(
                                (txn.correlation_id, entry.instrument_id), []
                            ).append(transferred)
                        rem = (rem - take).quantize(_QTY_QUANT)
                        if rem == _ZERO:
                            break
                continue

            # 2. TRANSFER_IN: require exact correlation_id match when paired; reject ambiguous pairs.
            if txn.txn_type == "TRANSFER_IN":
                for entry in asset_entries:
                    if entry.direction != "DEBIT" or entry.instrument_id is None:
                        continue
                    qty_in = Decimal(entry.quantity).quantize(_QTY_QUANT)

                    if txn.correlation_id is not None:
                        buf = pending_transfers.get((txn.correlation_id, entry.instrument_id))
                        buf_available = sum((slc.qty for slc in buf), _ZERO) if buf else _ZERO
                        if not buf or buf_available < qty_in:
                            raise InvalidFinancialValueError(
                                f"Unmatched or insufficient correlated transfer buffer for "
                                f"correlation_id={txn.correlation_id} instrument={entry.instrument_id}: "
                                f"requested={qty_in}, available={buf_available}."
                            )
                        rem_in = qty_in
                        while buf and rem_in > _ZERO:
                            slc = buf.pop(0)
                            take = min(slc.qty, rem_in)
                            if slc.qty > take:
                                buf.insert(
                                    0,
                                    _TransferredLotSlice(
                                        lot_origin=slc.lot_origin,
                                        acquired_date=slc.acquired_date,
                                        holding_period_start_date=slc.holding_period_start_date,
                                        qty=(slc.qty - take).quantize(_QTY_QUANT),
                                        unit_cost_native=slc.unit_cost_native,
                                        unit_cost_base=slc.unit_cost_base,
                                        fmv_2018_01_31_base=slc.fmv_2018_01_31_base,
                                        sec_112a_eligible=slc.sec_112a_eligible,
                                        sec_112a_provenance=slc.sec_112a_provenance,
                                        opening_txn_id=slc.opening_txn_id,
                                    ),
                                )
                            lot = TaxLot(
                                id=uuid4(),
                                user_id=user_id,
                                portfolio_id=portfolio.id,
                                account_id=acct.id,
                                folio_key=folio_key,
                                instrument_id=entry.instrument_id,
                                opening_txn_id=txn.id,
                                source_ca_app_id=None,
                                rebuild_run_id=run_row.id,
                                lot_origin="TRANSFER_IN",
                                acquired_date=slc.acquired_date,
                                holding_period_start_date=slc.holding_period_start_date,
                                original_qty=take,
                                remaining_qty=take,
                                unit_cost_native=slc.unit_cost_native,
                                unit_cost_base=slc.unit_cost_base,
                                fmv_2018_01_31_base=slc.fmv_2018_01_31_base,
                                sec_112a_eligible=slc.sec_112a_eligible,
                                sec_112a_provenance=slc.sec_112a_provenance,
                                tax_rule_version=tax_rule_version,
                                jurisdiction="IN",
                                is_closed=False,
                                computed_at=now_utc,
                            )
                            self._db.add(lot)
                            created_lots.append(lot)
                            queues.setdefault(
                                (acct.id, folio_key, entry.instrument_id), []
                            ).append(lot)
                            rem_in = (rem_in - take).quantize(_QTY_QUANT)
                    else:
                        # External transfer-in with no prior uncorrelated TRANSFER_OUT in portfolio.
                        ev = evidence_by_txn.get(txn.id)
                        unit_cost_native = (Decimal(entry.amount) / qty_in).quantize(_COST_QUANT)
                        unit_cost_base = (Decimal(entry.base_amount) / qty_in).quantize(
                            _COST_QUANT
                        )
                        lot = TaxLot(
                            id=uuid4(),
                            user_id=user_id,
                            portfolio_id=portfolio.id,
                            account_id=acct.id,
                            folio_key=folio_key,
                            instrument_id=entry.instrument_id,
                            opening_txn_id=txn.id,
                            source_ca_app_id=None,
                            rebuild_run_id=run_row.id,
                            lot_origin="TRANSFER_IN",
                            acquired_date=txn.trade_date,
                            holding_period_start_date=txn.trade_date,
                            original_qty=qty_in,
                            remaining_qty=qty_in,
                            unit_cost_native=unit_cost_native,
                            unit_cost_base=unit_cost_base,
                            fmv_2018_01_31_base=ev.fmv_2018_01_31_base if ev else None,
                            sec_112a_eligible=bool(ev.sec_112a_eligible) if ev else False,
                            sec_112a_provenance=ev.provenance_note if ev else None,
                            tax_rule_version=tax_rule_version,
                            jurisdiction="IN",
                            is_closed=False,
                            computed_at=now_utc,
                        )
                        self._db.add(lot)
                        created_lots.append(lot)
                        queues.setdefault((acct.id, folio_key, entry.instrument_id), []).append(lot)
                continue

            # 3. Acquisitions: BUY, REINVESTMENT, or unit-bearing DIVIDEND (cash DIVIDEND ignored).
            if txn.txn_type == "DIVIDEND":
                if not any(e.direction == "DEBIT" for e in asset_entries):
                    continue
                lot_origin = "REINVESTMENT"
            elif txn.txn_type == "BUY":
                lot_origin = "BUY"
            elif txn.txn_type == "REINVESTMENT":
                lot_origin = "REINVESTMENT"
            else:
                lot_origin = ""

            if lot_origin:
                for entry in asset_entries:
                    if entry.direction != "DEBIT" or entry.instrument_id is None:
                        continue
                    qty = Decimal(entry.quantity).quantize(_QTY_QUANT)
                    # entry.amount & entry.base_amount already include capitalized acquisition fees.
                    unit_cost_native = (Decimal(entry.amount) / qty).quantize(_COST_QUANT)
                    unit_cost_base = (Decimal(entry.base_amount) / qty).quantize(_COST_QUANT)

                    ev = evidence_by_txn.get(txn.id)
                    lot = TaxLot(
                        id=uuid4(),
                        user_id=user_id,
                        portfolio_id=portfolio.id,
                        account_id=acct.id,
                        folio_key=folio_key,
                        instrument_id=entry.instrument_id,
                        opening_txn_id=txn.id,
                        source_ca_app_id=txn.corporate_action_application_id,
                        rebuild_run_id=run_row.id,
                        lot_origin=lot_origin,
                        acquired_date=txn.trade_date,
                        holding_period_start_date=txn.trade_date,
                        original_qty=qty,
                        remaining_qty=qty,
                        unit_cost_native=unit_cost_native,
                        unit_cost_base=unit_cost_base,
                        fmv_2018_01_31_base=ev.fmv_2018_01_31_base if ev else None,
                        sec_112a_eligible=bool(ev.sec_112a_eligible) if ev else False,
                        sec_112a_provenance=ev.provenance_note if ev else None,
                        tax_rule_version=tax_rule_version,
                        jurisdiction="IN",
                        is_closed=False,
                        computed_at=now_utc,
                    )
                    self._db.add(lot)
                    created_lots.append(lot)
                    queues.setdefault((acct.id, folio_key, entry.instrument_id), []).append(lot)
                continue

            # 4. Taxable Disposals: SELL (with balanced multi-entry proceeds allocation).
            if txn.txn_type == "SELL":
                credit_entries = [
                    e
                    for e in asset_entries
                    if e.direction == "CREDIT" and e.instrument_id is not None
                ]
                if not credit_entries:
                    continue
                txn_proceeds_base = (
                    Decimal(txn.net_amount) * Decimal(txn.fx_rate_to_base)
                ).quantize(_FIAT_QUANT)
                total_credit_base = sum((Decimal(e.base_amount) for e in credit_entries), _ZERO)
                allocated_entry_proceeds = _ZERO

                for entry_idx, entry in enumerate(credit_entries):
                    assert entry.instrument_id is not None
                    if entry_idx == len(credit_entries) - 1:
                        entry_proceeds_base = (
                            txn_proceeds_base - allocated_entry_proceeds
                        ).quantize(_FIAT_QUANT)
                    elif total_credit_base > _ZERO:
                        entry_proceeds_base = (
                            txn_proceeds_base * (Decimal(entry.base_amount) / total_credit_base)
                        ).quantize(_FIAT_QUANT)
                        allocated_entry_proceeds += entry_proceeds_base
                    else:
                        entry_proceeds_base = Decimal("0").quantize(_FIAT_QUANT)

                    inst = instruments[entry.instrument_id]
                    cat = categories[inst.category_id]
                    tax_asset_class = resolve_tax_asset_class(category=cat, instrument=inst)

                    disposal_qty_total = Decimal(entry.quantity).quantize(_QTY_QUANT)
                    sale_unit_price_base = (entry_proceeds_base / disposal_qty_total).quantize(
                        _COST_QUANT
                    )

                    pool = queues.get((acct.id, folio_key, entry.instrument_id), [])
                    available = sum(
                        (lot.remaining_qty for lot in pool if not lot.is_closed), _ZERO
                    )
                    if available < disposal_qty_total:
                        raise InsufficientPositionError(
                            f"Oversell detected for instrument={entry.instrument_id} "
                            f"account={acct.id} folio={folio_key!r}: "
                            f"requested={disposal_qty_total}, available={available}."
                        )

                    remaining_to_dispose = disposal_qty_total
                    allocated_slice_proceeds = _ZERO
                    matched_slices: list[tuple[TaxLot, Decimal]] = []
                    for lot in pool:
                        if lot.is_closed or lot.remaining_qty <= _ZERO:
                            continue
                        take = min(lot.remaining_qty, remaining_to_dispose)
                        lot.remaining_qty = (lot.remaining_qty - take).quantize(_QTY_QUANT)
                        if lot.remaining_qty == _ZERO:
                            lot.is_closed = True
                        matched_slices.append((lot, take))
                        remaining_to_dispose = (remaining_to_dispose - take).quantize(_QTY_QUANT)
                        if remaining_to_dispose == _ZERO:
                            break

                    for idx, (lot, take_qty) in enumerate(matched_slices):
                        if idx == len(matched_slices) - 1:
                            slice_proceeds = (
                                entry_proceeds_base - allocated_slice_proceeds
                            ).quantize(_FIAT_QUANT)
                        else:
                            slice_proceeds = (
                                entry_proceeds_base * (take_qty / disposal_qty_total)
                            ).quantize(_FIAT_QUANT)
                            allocated_slice_proceeds += slice_proceeds

                        eff_unit_cost_base, gf_applied = compute_sec_112a_unit_cost_base(
                            asset_class=tax_asset_class,
                            acquired_date=lot.acquired_date,
                            disposed_date=txn.trade_date,
                            actual_unit_cost_base=lot.unit_cost_base,
                            sale_unit_price_base=sale_unit_price_base,
                            fmv_2018_01_31_unit_base=lot.fmv_2018_01_31_base,
                            sec_112a_eligible=lot.sec_112a_eligible,
                        )
                        if gf_applied:
                            sec_112a_provenance.append(
                                {
                                    "opening_txn_id": str(lot.opening_txn_id),
                                    "disposal_txn_id": str(txn.id),
                                    "fmv_2018_01_31_base": str(lot.fmv_2018_01_31_base),
                                    "provenance_note": lot.sec_112a_provenance,
                                }
                            )

                        cost_basis_base = (eff_unit_cost_base * take_qty).quantize(_FIAT_QUANT)
                        realized_gain_base = (slice_proceeds - cost_basis_base).quantize(
                            _FIAT_QUANT
                        )
                        classification = classify_indian_capital_gain(
                            asset_class=tax_asset_class,
                            holding_period_start_date=lot.holding_period_start_date,
                            disposed_date=txn.trade_date,
                            tax_rule_version=tax_rule_version,
                        )
                        disp = TaxLotDisposal(
                            id=uuid4(),
                            user_id=user_id,
                            portfolio_id=portfolio.id,
                            tax_lot_id=lot.id,
                            disposal_txn_id=txn.id,
                            source_ca_app_id=None,
                            rebuild_run_id=run_row.id,
                            disposed_date=txn.trade_date,
                            disposed_qty=take_qty,
                            proceeds_base=slice_proceeds,
                            cost_basis_base=cost_basis_base,
                            realized_gain_base=realized_gain_base,
                            holding_days=classification.holding_days,
                            term_classification=classification.term_classification,
                            tax_rule_version=tax_rule_version,
                            jurisdiction="IN",
                            grandfathering_applied=gf_applied,
                            computed_at=now_utc,
                        )
                        self._db.add(disp)
                        created_disposals.append(disp)

        # Ensure no correlated internal TRANSFER_OUT slices remain unmatched at end of replay.
        unmatched = [
            (str(corr_id), str(inst_id), str(slc.qty))
            for (corr_id, inst_id), buf in pending_transfers.items()
            for slc in buf
            if slc.qty > _ZERO
        ]
        if unmatched:
            raise InvalidFinancialValueError(
                f"Unmatched correlated TRANSFER_OUT slices remain at end of replay: {unmatched}."
            )

        run_row.status = "COMPLETED"
        run_row.lot_count = len(created_lots)
        run_row.disposal_count = len(created_disposals)
        notes_payload: dict[str, Any] = {}
        if sec_112a_provenance:
            notes_payload["sec_112a_provenance"] = sec_112a_provenance
        if external_transfers_out:
            notes_payload["external_transfers_out"] = external_transfers_out
        if ca_review_flags:
            notes_payload["ca_review_flags"] = ca_review_flags
        run_row.notes = json.dumps(notes_payload) if notes_payload else None

        await append_audit_event(
            self._db,
            event_type="tax_lots_rebuilt",
            actor_type="user",
            actor_id=user_id,
            resource_type="tax_lot_rebuild_run",
            resource_id=str(run_row.id),
            action_metadata={
                "portfolio_id": str(portfolio.id),
                "tax_rule_version": tax_rule_version,
                "trigger_reason": trigger_reason,
                "lot_count": len(created_lots),
                "disposal_count": len(created_disposals),
                "sec_112a_provenance": sec_112a_provenance,
                "external_transfers_out": external_transfers_out,
                "ca_review_flags": ca_review_flags,
            },
        )
        await self._db.flush()

        open_count = sum(1 for lot in created_lots if not lot.is_closed)
        return TaxLotRebuildResult(
            rebuild_run_id=run_row.id,
            portfolio_id=portfolio.id,
            tax_rule_version=tax_rule_version,
            jurisdiction="IN",
            lot_count=len(created_lots),
            disposal_count=len(created_disposals),
            open_lot_count=open_count,
            computed_at=now_utc,
            sec_112a_provenance=sec_112a_provenance,
            ca_review_flags=ca_review_flags,
        )
