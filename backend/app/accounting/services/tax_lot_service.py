"""Phase A1.2 — Deterministic Ordinary FIFO Tax-Lot Replay Engine.

Replays immutable ledger transactions (acquisitions, unit reinvestments, and disposals)
into derived ``tax_lots`` and ``tax_lot_disposals`` per ``(account_id, folio_key, instrument_id)``.
Preserves existing WAC performance accounting, valuation, and reconciliation untouched.
Corporate-action FIFO replay is deferred to Phase A1.3.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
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
    FinancialInstrument,
    TaxLot,
    TaxLotDisposal,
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
    fmv_2018_01_31_base: Decimal
    provenance_note: str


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
    """Map instrument & category metadata to an Indian tax asset class."""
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
        if meta.get("mf_category") == "equity" or country in {"", "IN"}:
            return "equity_mf"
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
        evidence_map = sec_112a_evidence_by_txn or {}

        # Delete existing derived tax-lot projection atomically inside current transaction.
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

        # Load non-reversed posted transactions in strict chronological order.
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
                    .order_by(TransactionEntry.id.asc())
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

        # FIFO queues keyed by (account_id, folio_key, instrument_id).
        queues: dict[tuple[UUID, str, UUID], list[TaxLot]] = {}
        created_lots: list[TaxLot] = []
        created_disposals: list[TaxLotDisposal] = []
        sec_112a_provenance: list[dict[str, Any]] = []

        for txn in txns:
            if (
                txn.txn_type in {"SPLIT", "BONUS", "MERGER"}
                or txn.corporate_action_application_id is not None
            ):
                raise InvalidFinancialValueError(
                    f"Corporate-action transaction {txn.id} ({txn.txn_type}) requires Phase A1.3 replay."
                )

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

            # Cash DIVIDEND (no ASSET_POSITION debit) MUST NOT create a tax lot.
            if txn.txn_type == "DIVIDEND":
                debit_assets = [e for e in asset_entries if e.direction == "DEBIT"]
                if not debit_assets:
                    continue
                lot_origin = "REINVESTMENT"
            elif txn.txn_type == "BUY":
                lot_origin = "BUY"
            elif txn.txn_type == "TRANSFER_IN":
                lot_origin = "TRANSFER_IN"
            elif txn.txn_type == "REINVESTMENT":
                lot_origin = "REINVESTMENT"
            else:
                lot_origin = ""

            if lot_origin:
                for entry in asset_entries:
                    if entry.direction != "DEBIT" or entry.instrument_id is None:
                        continue
                    qty = Decimal(entry.quantity).quantize(_QTY_QUANT)
                    unit_cost_native = (Decimal(entry.amount) / qty).quantize(_COST_QUANT)
                    entry_amount_base = Decimal(entry.amount) * Decimal(entry.fx_rate_to_base)
                    unit_cost_base = (entry_amount_base / qty).quantize(_COST_QUANT)

                    ev = evidence_map.get(txn.id)
                    fmv_2018 = ev.fmv_2018_01_31_base if ev is not None else None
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
                        lot_origin=lot_origin,
                        acquired_date=txn.trade_date,
                        holding_period_start_date=txn.trade_date,
                        original_qty=qty,
                        remaining_qty=qty,
                        unit_cost_native=unit_cost_native,
                        unit_cost_base=unit_cost_base,
                        fmv_2018_01_31_base=fmv_2018,
                        tax_rule_version=tax_rule_version,
                        jurisdiction="IN",
                        is_closed=False,
                        computed_at=now_utc,
                    )
                    self._db.add(lot)
                    created_lots.append(lot)
                    queues.setdefault((acct.id, folio_key, entry.instrument_id), []).append(lot)
                continue

            if txn.txn_type in {"SELL", "TRANSFER_OUT"}:
                for entry in asset_entries:
                    if entry.direction != "CREDIT" or entry.instrument_id is None:
                        continue
                    inst = instruments[entry.instrument_id]
                    cat = categories[inst.category_id]
                    tax_asset_class = resolve_tax_asset_class(category=cat, instrument=inst)

                    disposal_qty_total = Decimal(entry.quantity).quantize(_QTY_QUANT)
                    total_proceeds_base = (
                        (Decimal(txn.net_amount) * Decimal(txn.fx_rate_to_base)).quantize(
                            _FIAT_QUANT
                        )
                        if txn.txn_type == "SELL"
                        else (Decimal(entry.amount) * Decimal(entry.fx_rate_to_base)).quantize(
                            _FIAT_QUANT
                        )
                    )
                    sale_unit_price_base = (total_proceeds_base / disposal_qty_total).quantize(
                        _COST_QUANT
                    )

                    pool = queues.get((acct.id, folio_key, entry.instrument_id), [])
                    available = sum((lot.remaining_qty for lot in pool if not lot.is_closed), _ZERO)
                    if available < disposal_qty_total:
                        raise InsufficientPositionError(
                            f"Oversell detected for instrument={entry.instrument_id} "
                            f"account={acct.id} folio={folio_key!r}: "
                            f"requested={disposal_qty_total}, available={available}."
                        )

                    remaining_to_dispose = disposal_qty_total
                    allocated_proceeds = _ZERO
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
                            slice_proceeds = (total_proceeds_base - allocated_proceeds).quantize(
                                _FIAT_QUANT
                            )
                        else:
                            slice_proceeds = (
                                total_proceeds_base * (take_qty / disposal_qty_total)
                            ).quantize(_FIAT_QUANT)
                            allocated_proceeds += slice_proceeds

                        open_ev = (
                            evidence_map.get(lot.opening_txn_id)
                            if lot.opening_txn_id is not None
                            else None
                        )
                        sec_112a_eligible = bool(open_ev.eligible) if open_ev is not None else False
                        eff_unit_cost_base, gf_applied = compute_sec_112a_unit_cost_base(
                            asset_class=tax_asset_class,
                            acquired_date=lot.acquired_date,
                            disposed_date=txn.trade_date,
                            actual_unit_cost_base=lot.unit_cost_base,
                            sale_unit_price_base=sale_unit_price_base,
                            fmv_2018_01_31_unit_base=lot.fmv_2018_01_31_base,
                            sec_112a_eligible=sec_112a_eligible,
                        )
                        if gf_applied and open_ev is not None:
                            sec_112a_provenance.append(
                                {
                                    "opening_txn_id": str(lot.opening_txn_id),
                                    "disposal_txn_id": str(txn.id),
                                    "fmv_2018_01_31_base": str(lot.fmv_2018_01_31_base),
                                    "provenance_note": open_ev.provenance_note,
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

        run_row.status = "COMPLETED"
        run_row.lot_count = len(created_lots)
        run_row.disposal_count = len(created_disposals)
        run_row.notes = (
            json.dumps({"sec_112a_provenance": sec_112a_provenance})
            if sec_112a_provenance
            else None
        )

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
        )
