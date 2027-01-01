"""Stage 2 two-layer deterministic duplicate detection and canonical hash computation."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID

from app.accounting.decimal_ctx import FIAT_QUANT, PRICE_QUANT, QTY_QUANT
from app.accounting.services.import_normalization import NormalizedImportRow

_MAX_UTC = datetime.max.replace(tzinfo=timezone.utc)
_ZERO_QTY = Decimal("0").quantize(QTY_QUANT)
_ZERO_PRICE = Decimal("0").quantize(PRICE_QUANT)
_ZERO_FIAT = Decimal("0").quantize(FIAT_QUANT)


def format_12dp(value: Decimal) -> str:
    return f"{value.quantize(QTY_QUANT):.12f}"


def format_10dp(value: Decimal) -> str:
    return f"{value.quantize(PRICE_QUANT):.10f}"


def format_6dp(value: Decimal) -> str:
    return f"{value.quantize(FIAT_QUANT):.6f}"


EconomicTupleKey = tuple[
    UUID,         # portfolio_id
    UUID,         # account_id
    UUID | None,  # instrument_id
    str,          # txn_type
    date,         # trade_date
    str,          # qty_12dp
    str,          # unit_price_10dp
    str,          # net_amount_6dp
    str,          # currency
]


@dataclass(frozen=True)
class ExistingLedgerCandidate:
    """Non-reversed committed transaction summary for cross-source fuzzy duplicate checks."""

    txn_id: UUID
    source_type: str
    external_ref_id: str | None
    instrument_id: UUID | None
    txn_type: str
    trade_date: date
    currency: str
    net_amount: Decimal
    quantity: Decimal = _ZERO_QTY
    unit_price: Decimal = _ZERO_PRICE


def compute_candidate_dedup_hash(
    *,
    portfolio_id: UUID,
    account_id: UUID,
    source_type: str,
    external_ref_id: str | None,
    instrument_id: UUID | None,
    txn_type: str,
    trade_date: date,
    quantity: Decimal,
    unit_price: Decimal,
    net_amount: Decimal,
    currency: str,
    occurrence_index: int,
) -> str:
    """Compute the canonical SHA-256 ``candidate_dedup_hash`` per spec §3.2."""
    raw = "|".join(
        [
            str(portfolio_id),
            str(account_id),
            source_type if external_ref_id else "",
            external_ref_id or "",
            str(instrument_id) if instrument_id else "",
            txn_type,
            trade_date.isoformat(),
            format_12dp(quantity),
            format_10dp(unit_price),
            format_6dp(net_amount),
            currency,
            str(occurrence_index),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_economic_tuple_key(
    *,
    portfolio_id: UUID,
    account_id: UUID,
    instrument_id: UUID | None,
    txn_type: str,
    trade_date: date,
    quantity: Decimal,
    unit_price: Decimal,
    net_amount: Decimal,
    currency: str,
) -> EconomicTupleKey:
    return (
        portfolio_id,
        account_id,
        instrument_id,
        txn_type,
        trade_date,
        format_12dp(quantity),
        format_10dp(unit_price),
        format_6dp(net_amount),
        currency,
    )


def _find_fuzzy_match(
    *,
    row: NormalizedImportRow,
    source_type: str,
    fuzzy_candidates: list[ExistingLedgerCandidate],
) -> ExistingLedgerCandidate | None:
    if row.trade_date is None or row.txn_type is None or row.currency is None:
        return None
    tol = max(Decimal("0.01"), (abs(row.net_amount) * Decimal("0.001")).quantize(FIAT_QUANT))
    for cand in fuzzy_candidates:
        if cand.instrument_id != row.instrument_id:
            continue
        if cand.txn_type != row.txn_type or cand.currency != row.currency:
            continue
        if abs((cand.trade_date - row.trade_date).days) > 1:
            continue
        if abs(cand.net_amount - row.net_amount) > tol:
            continue
        # Only trigger cross-source, different-ref, or near-duplicate (date/amount delta) suspicion.
        if (
            cand.source_type != source_type
            or (row.external_ref_id and cand.external_ref_id != row.external_ref_id)
            or cand.trade_date != row.trade_date
            or cand.net_amount != row.net_amount
        ):
            return cand
    return None


def classify_batch_duplicates(
    *,
    rows: list[NormalizedImportRow],
    portfolio_id: UUID,
    account_id: UUID | None,
    source_type: str,
    existing_ext_refs: dict[tuple[str, str], list[ExistingLedgerCandidate]],
    existing_economic_counts: dict[EconomicTupleKey, int],
    fuzzy_candidates: list[ExistingLedgerCandidate],
) -> None:
    """Assign ``candidate_dedup_hash`` and duplicate status deterministically in place."""
    seen_ext_refs_in_batch: dict[tuple[str, str], list[EconomicTupleKey]] = {}
    no_ref_groups: dict[EconomicTupleKey, list[NormalizedImportRow]] = {}

    for row in rows:
        if not row.is_valid:
            row.status = "INVALID"
            row.candidate_dedup_hash = None
            continue

        if row.record_kind in {"holding_snapshot", "cash_balance", "corporate_action"}:
            row.status = "VALID"
            row.candidate_dedup_hash = None
            continue

        if account_id is None:
            row.add_error(
                "ACCOUNT_REQUIRED_FOR_TRANSACTION",
                "account_id is required to stage committable transaction or dividend rows.",
            )
            row.status = "INVALID"
            row.candidate_dedup_hash = None
            continue

        assert row.txn_type is not None
        assert row.trade_date is not None
        assert row.currency is not None

        if row.external_ref_id:
            row.candidate_dedup_hash = compute_candidate_dedup_hash(
                portfolio_id=portfolio_id,
                account_id=account_id,
                source_type=source_type,
                external_ref_id=row.external_ref_id,
                instrument_id=row.instrument_id,
                txn_type=row.txn_type,
                trade_date=row.trade_date,
                quantity=row.quantity,
                unit_price=row.unit_price,
                net_amount=row.net_amount,
                currency=row.currency,
                occurrence_index=0,
            )
            ref_key = (source_type, row.external_ref_id)
            row_econ_key = build_economic_tuple_key(
                portfolio_id=portfolio_id,
                account_id=account_id,
                instrument_id=row.instrument_id,
                txn_type=row.txn_type,
                trade_date=row.trade_date,
                quantity=row.quantity,
                unit_price=row.unit_price,
                net_amount=row.net_amount,
                currency=row.currency,
            )
            ledger_matches = existing_ext_refs.get(ref_key, [])
            if ledger_matches:
                exact_ledger = any(
                    build_economic_tuple_key(
                        portfolio_id=portfolio_id,
                        account_id=account_id,
                        instrument_id=c.instrument_id,
                        txn_type=c.txn_type,
                        trade_date=c.trade_date,
                        quantity=c.quantity,
                        unit_price=c.unit_price,
                        net_amount=c.net_amount,
                        currency=c.currency,
                    )
                    == row_econ_key
                    for c in ledger_matches
                )
                if exact_ledger:
                    row.status = "DUPLICATE_EXACT"
                else:
                    row.status = "DUPLICATE_SUSPECTED"
                    row.suspected_match_txn_id = str(ledger_matches[0].txn_id)
            elif ref_key in seen_ext_refs_in_batch:
                if row_econ_key in seen_ext_refs_in_batch[ref_key]:
                    row.status = "DUPLICATE_EXACT"
                else:
                    row.status = "DUPLICATE_SUSPECTED"
                seen_ext_refs_in_batch[ref_key].append(row_econ_key)
            else:
                seen_ext_refs_in_batch[ref_key] = [row_econ_key]
                fuzzy = _find_fuzzy_match(
                    row=row, source_type=source_type, fuzzy_candidates=fuzzy_candidates
                )
                if fuzzy is not None:
                    row.status = "DUPLICATE_SUSPECTED"
                    row.suspected_match_txn_id = str(fuzzy.txn_id)
                else:
                    row.status = "VALID"
        else:
            econ_key = build_economic_tuple_key(
                portfolio_id=portfolio_id,
                account_id=account_id,
                instrument_id=row.instrument_id,
                txn_type=row.txn_type,
                trade_date=row.trade_date,
                quantity=row.quantity,
                unit_price=row.unit_price,
                net_amount=row.net_amount,
                currency=row.currency,
            )
            no_ref_groups.setdefault(econ_key, []).append(row)

    if account_id is None:
        return

    for econ_key, group in no_ref_groups.items():
        group.sort(
            key=lambda r: (
                r.execution_timestamp_utc if r.execution_timestamp_utc is not None else _MAX_UTC,
                r.row_number,
            )
        )
        existing_count = existing_economic_counts.get(econ_key, 0)
        for occ_idx, row in enumerate(group, start=1):
            assert row.txn_type is not None
            assert row.trade_date is not None
            assert row.currency is not None
            row.candidate_dedup_hash = compute_candidate_dedup_hash(
                portfolio_id=portfolio_id,
                account_id=account_id,
                source_type=source_type,
                external_ref_id=None,
                instrument_id=row.instrument_id,
                txn_type=row.txn_type,
                trade_date=row.trade_date,
                quantity=row.quantity,
                unit_price=row.unit_price,
                net_amount=row.net_amount,
                currency=row.currency,
                occurrence_index=occ_idx,
            )
            if occ_idx <= existing_count:
                row.status = "DUPLICATE_EXACT"
            elif existing_count > 0:
                row.status = "DUPLICATE_SUSPECTED"
            else:
                fuzzy = _find_fuzzy_match(
                    row=row, source_type=source_type, fuzzy_candidates=fuzzy_candidates
                )
                if fuzzy is not None:
                    row.status = "DUPLICATE_SUSPECTED"
                    row.suspected_match_txn_id = str(fuzzy.txn_id)
                else:
                    row.status = "VALID"
