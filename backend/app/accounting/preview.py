"""Canonical corporate-action preview payload and SHA-256 digest helper.

Implements the Rev 4 preview-freshness contract from
docs/architecture/accounting/CORPORATE_ACTIONS_DESIGN.md §3.5.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.accounting.decimal_ctx import (
    FIAT_QUANT,
    PRICE_QUANT,
    QTY_QUANT,
    RATIO_QUANT,
    format_exact_decimal,
)

PREVIEW_SCHEMA_VERSION = 1


def _opt_uuid(value: UUID | None) -> str | None:
    return str(value) if value is not None else None


def _opt_date(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _opt_dt(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _opt_dec(value: Decimal | None, quant: Decimal) -> str | None:
    return format_exact_decimal(value, quant) if value is not None else None


def canonical_preview_payload(
    *,
    corporate_action_id: UUID,
    corporate_action_event_version: int,
    corporate_action_updated_at: datetime,
    event_status: str,
    action_type: str,
    ex_date: date,
    record_date: date | None,
    allotment_date: date | None,
    ratio_numerator: Decimal | None,
    ratio_denominator: Decimal | None,
    cost_allocation_ratio: Decimal | None,
    cash_per_unit: Decimal | None,
    issue_price_per_unit: Decimal | None,
    currency: str | None,
    target_instrument_id: UUID | None,
    cash_in_lieu_policy: str,
    user_id: UUID,
    portfolio_id: UUID,
    account_id: UUID,
    eligible_quantity: Decimal,
    eligible_cost_basis_base: Decimal,
    affecting_txn_count: int,
    last_affecting_txn_id: UUID | None,
    last_affecting_sequence_no: int | None,
    quantity_scale: int,
    allows_fractional: bool,
    cost_basis_method: str,
    duplicate_check_status: str,
    matched_external_txn_id: UUID | None,
    calculated_new_qty: Decimal | None,
    fractional_qty_residual: Decimal | None,
    cash_in_lieu_expected: Decimal | None,
) -> dict[str, Any]:
    """Build deterministic JSON-serializable preview dict covering all drift-sensitive state."""
    return {
        "schema_version": PREVIEW_SCHEMA_VERSION,
        "corporate_action_id": str(corporate_action_id),
        "corporate_action_event_version": int(corporate_action_event_version),
        "corporate_action_updated_at": _opt_dt(corporate_action_updated_at),
        "event_status": event_status,
        "action_parameters": {
            "action_type": action_type,
            "ex_date": _opt_date(ex_date),
            "record_date": _opt_date(record_date),
            "allotment_date": _opt_date(allotment_date),
            "ratio_numerator": _opt_dec(ratio_numerator, RATIO_QUANT),
            "ratio_denominator": _opt_dec(ratio_denominator, RATIO_QUANT),
            "cost_allocation_ratio": _opt_dec(cost_allocation_ratio, RATIO_QUANT),
            "cash_per_unit": _opt_dec(cash_per_unit, PRICE_QUANT),
            "issue_price_per_unit": _opt_dec(issue_price_per_unit, PRICE_QUANT),
            "currency": currency,
            "target_instrument_id": _opt_uuid(target_instrument_id),
            "cash_in_lieu_policy": cash_in_lieu_policy,
        },
        "account_scope": {
            "user_id": str(user_id),
            "portfolio_id": str(portfolio_id),
            "account_id": str(account_id),
        },
        "ledger_snapshot": {
            "eligible_quantity": format_exact_decimal(eligible_quantity, QTY_QUANT),
            "eligible_cost_basis_base": format_exact_decimal(eligible_cost_basis_base, FIAT_QUANT),
            "affecting_txn_count": int(affecting_txn_count),
            "last_affecting_txn_id": _opt_uuid(last_affecting_txn_id),
            "last_affecting_sequence_no": last_affecting_sequence_no,
        },
        "accounting_rules": {
            "quantity_scale": int(quantity_scale),
            "allows_fractional": bool(allows_fractional),
            "cost_basis_method": cost_basis_method,
        },
        "duplicate_check": {
            "duplicate_check_status": duplicate_check_status,
            "matched_external_txn_id": _opt_uuid(matched_external_txn_id),
        },
        "computed_output": {
            "calculated_new_qty": _opt_dec(calculated_new_qty, QTY_QUANT),
            "fractional_qty_residual": _opt_dec(fractional_qty_residual, QTY_QUANT),
            "cash_in_lieu_expected": _opt_dec(cash_in_lieu_expected, FIAT_QUANT),
        },
    }


def compute_preview_sha256(payload: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest of a corporate-action preview payload."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
