"""Stage 2 normalization, workflow-matrix enforcement, and Decimal/date validation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from app.accounting.decimal_ctx import (
    FIAT_QUANT,
    PRICE_QUANT,
    QTY_QUANT,
    quantize_fiat,
    quantize_price,
    quantize_qty,
)
from app.accounting.errors import InvalidFinancialValueError
from app.accounting.services.import_parsers import ParsedRawRow
from app.accounting.types import TxnType, validate_iso_currency
from app.core.logging import redact_text

ALLOWED_TRANSACTION_IMPORT_TXN_TYPES: frozenset[TxnType] = frozenset(
    {
        TxnType.BUY,
        TxnType.SELL,
        TxnType.DEPOSIT,
        TxnType.WITHDRAWAL,
        TxnType.FEES,
        TxnType.TAX,
        TxnType.INTEREST,
        TxnType.TRANSFER_IN,
        TxnType.TRANSFER_OUT,
    }
)

ALLOWED_DIVIDEND_IMPORT_TXN_TYPES: frozenset[TxnType] = frozenset({TxnType.DIVIDEND})

CORPORATE_ACTION_IMPORT_TYPES: frozenset[TxnType] = frozenset(
    {TxnType.SPLIT, TxnType.BONUS, TxnType.MERGER, TxnType.REINVESTMENT}
)

FORBIDDEN_IMPORT_TXN_TYPES: frozenset[TxnType] = frozenset(
    {TxnType.ADJUSTMENT, TxnType.REVERSAL}
)

RECORD_KIND_WORKFLOW_MATRIX: dict[str, dict[str, Any]] = {
    "transaction": {
        "committable_to_ledger": True,
        "allowed_txn_types": ALLOWED_TRANSACTION_IMPORT_TXN_TYPES,
        "target_engine": "PostingService.post_transaction",
    },
    "dividend": {
        "committable_to_ledger": True,
        "allowed_txn_types": ALLOWED_DIVIDEND_IMPORT_TXN_TYPES,
        "target_engine": "PostingService.post_transaction",
    },
    "holding_snapshot": {
        "committable_to_ledger": False,
        "allowed_txn_types": frozenset(),
        "target_engine": "ReconciliationService",
    },
    "cash_balance": {
        "committable_to_ledger": False,
        "allowed_txn_types": frozenset(),
        "target_engine": "ReconciliationService",
    },
    "corporate_action": {
        "committable_to_ledger": False,
        "allowed_txn_types": CORPORATE_ACTION_IMPORT_TYPES,
        "target_engine": "CorporateActionEventService",
    },
    "unknown": {
        "committable_to_ledger": False,
        "allowed_txn_types": frozenset(),
        "target_engine": "ManualInspectionOnly",
    },
}

_LABEL_TO_KIND_AND_TYPE: dict[str, tuple[str, str | None]] = {
    "buy": ("transaction", TxnType.BUY.value),
    "purchase": ("transaction", TxnType.BUY.value),
    "sip": ("transaction", TxnType.BUY.value),
    "switch in": ("transaction", TxnType.BUY.value),
    "switch_in": ("transaction", TxnType.BUY.value),
    "sell": ("transaction", TxnType.SELL.value),
    "sale": ("transaction", TxnType.SELL.value),
    "redemption": ("transaction", TxnType.SELL.value),
    "switch out": ("transaction", TxnType.SELL.value),
    "switch_out": ("transaction", TxnType.SELL.value),
    "deposit": ("transaction", TxnType.DEPOSIT.value),
    "payin": ("transaction", TxnType.DEPOSIT.value),
    "funds added": ("transaction", TxnType.DEPOSIT.value),
    "withdrawal": ("transaction", TxnType.WITHDRAWAL.value),
    "payout": ("transaction", TxnType.WITHDRAWAL.value),
    "funds withdrawn": ("transaction", TxnType.WITHDRAWAL.value),
    "dividend": ("dividend", TxnType.DIVIDEND.value),
    "idcw": ("dividend", TxnType.DIVIDEND.value),
    "interest": ("transaction", TxnType.INTEREST.value),
    "fee": ("transaction", TxnType.FEES.value),
    "fees": ("transaction", TxnType.FEES.value),
    "charges": ("transaction", TxnType.FEES.value),
    "brokerage": ("transaction", TxnType.FEES.value),
    "dp charges": ("transaction", TxnType.FEES.value),
    "tax": ("transaction", TxnType.TAX.value),
    "stt": ("transaction", TxnType.TAX.value),
    "stamp duty": ("transaction", TxnType.TAX.value),
    "tds": ("transaction", TxnType.TAX.value),
    "gst": ("transaction", TxnType.TAX.value),
    "transfer in": ("transaction", TxnType.TRANSFER_IN.value),
    "transfer_in": ("transaction", TxnType.TRANSFER_IN.value),
    "transfer out": ("transaction", TxnType.TRANSFER_OUT.value),
    "transfer_out": ("transaction", TxnType.TRANSFER_OUT.value),
    "split": ("corporate_action", TxnType.SPLIT.value),
    "bonus": ("corporate_action", TxnType.BONUS.value),
    "merger": ("corporate_action", TxnType.MERGER.value),
    "reinvestment": ("corporate_action", TxnType.REINVESTMENT.value),
    "holding": ("holding_snapshot", None),
    "holding_snapshot": ("holding_snapshot", None),
    "closing_balance": ("holding_snapshot", None),
    "cash_balance": ("cash_balance", None),
    "ledger_cash": ("cash_balance", None),
}

_ASSET_REQUIRING_TXN_TYPES = frozenset(
    {
        TxnType.BUY.value,
        TxnType.SELL.value,
        TxnType.DIVIDEND.value,
        TxnType.TRANSFER_IN.value,
        TxnType.TRANSFER_OUT.value,
    }
)

_ZERO_QTY = Decimal("0").quantize(QTY_QUANT)
_ZERO_PRICE = Decimal("0").quantize(PRICE_QUANT)
_ZERO_FIAT = Decimal("0").quantize(FIAT_QUANT)
_DATE_FMTS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d")
_INR_DEFAULT_SOURCES = frozenset(
    {"groww_csv", "groww_xlsx", "cas_cams", "cas_kfintech", "cas_nsdl_cdsl"}
)
_NUMERIC_CLEAN_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")


_ISIN_STRICT_RE = re.compile(r"^IN[A-Z0-9]{10}$")
_CAS_SOURCES_SET = frozenset({"cas_cams", "cas_kfintech", "cas_nsdl_cdsl"})
_PII_PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
_PII_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PII_PHONE_RE = re.compile(r"\b(?:\+91[-\s]?)?[6-9]\d{9}\b")


def sanitize_import_description(raw: str, *, max_len: int = 200) -> str:
    """Centralized PII and secret redaction for imported description fields."""
    cleaned = _PII_PAN_RE.sub("[PAN_REDACTED]", raw)
    cleaned = _PII_EMAIL_RE.sub("[EMAIL_REDACTED]", cleaned)
    cleaned = _PII_PHONE_RE.sub("[PHONE_REDACTED]", cleaned)
    cleaned = redact_text(cleaned)
    return " ".join(cleaned.split())[:max_len]


@dataclass(frozen=True)
class NormalizedHoldingSnapshot:
    """Dedicated PII-safe schema for CAS ``holding_snapshot`` import records."""

    row_number: int
    cas_source: str
    statement_date: date
    folio_number: str | None
    depository_account_ref: str | None
    external_position_key: str
    scheme_or_security_name: str
    isin: str | None
    amfi_code: str | None
    closing_units: Decimal
    cost_basis: Decimal | None
    market_value: Decimal | None
    nav_or_price: Decimal | None
    currency: str
    instrument_id: UUID | None = None

    def to_dict(self, *, instrument_id: UUID | None = None) -> dict[str, Any]:
        eff_inst = instrument_id if instrument_id is not None else self.instrument_id
        out: dict[str, Any] = {
            "row_number": self.row_number,
            "record_kind": "holding_snapshot",
            "cas_source": self.cas_source,
            "statement_date": self.statement_date.isoformat(),
            "folio_number": self.folio_number,
            "depository_account_ref": self.depository_account_ref,
            "external_position_key": self.external_position_key,
            "scheme_or_security_name": self.scheme_or_security_name,
            "isin": self.isin,
            "amfi_code": self.amfi_code,
            "instrument_id": str(eff_inst) if eff_inst else None,
            "closing_units": str(self.closing_units),
            "cost_basis": str(self.cost_basis) if self.cost_basis is not None else None,
            "market_value": str(self.market_value) if self.market_value is not None else None,
            "nav_or_price": str(self.nav_or_price) if self.nav_or_price is not None else None,
            "currency": self.currency,
        }
        return out


@dataclass
class NormalizedImportRow:
    """Normalized representation of a single ``ImportRecord`` row."""

    row_number: int
    record_kind: str
    txn_type: str | None
    trade_date: date | None
    execution_timestamp_utc: datetime | None
    currency: str | None
    quantity: Decimal
    unit_price: Decimal
    gross_amount: Decimal
    fees_amount: Decimal
    taxes_amount: Decimal
    net_amount: Decimal
    external_ref_id: str | None
    instrument_hints: list[tuple[str, str]]
    instrument_id: UUID | None
    validation_errors: list[dict[str, str]]
    candidate_dedup_hash: str | None = None
    status: str = "VALID"
    suspected_match_txn_id: str | None = None
    txn_subtype: str | None = None
    source_description: str | None = None
    statement_date: date | None = None
    snapshot_payload: NormalizedHoldingSnapshot | None = None

    @property
    def is_valid(self) -> bool:
        return not self.validation_errors and self.record_kind != "unknown"

    def add_error(self, code: str, message: str) -> None:
        self.validation_errors.append({"code": code, "message": message})

    def to_normalized_json(self) -> dict[str, Any]:
        if self.record_kind == "holding_snapshot" and self.snapshot_payload is not None:
            payload = self.snapshot_payload.to_dict(instrument_id=self.instrument_id)
            if self.txn_subtype is not None:
                payload["txn_subtype"] = self.txn_subtype
            if self.source_description is not None:
                payload["source_description"] = self.source_description
            return payload
        payload: dict[str, Any] = {
            "row_number": self.row_number,
            "record_kind": self.record_kind,
            "txn_type": self.txn_type,
            "trade_date": self.trade_date.isoformat() if self.trade_date else None,
            "execution_timestamp_utc": (
                self.execution_timestamp_utc.isoformat()
                if self.execution_timestamp_utc
                else None
            ),
            "currency": self.currency,
            "quantity": str(self.quantity),
            "unit_price": str(self.unit_price),
            "gross_amount": str(self.gross_amount),
            "fees_amount": str(self.fees_amount),
            "taxes_amount": str(self.taxes_amount),
            "net_amount": str(self.net_amount),
            "external_ref_id": self.external_ref_id,
            "instrument_id": str(self.instrument_id) if self.instrument_id else None,
            "instrument_hints": [
                {"id_type": id_type, "id_value": id_val}
                for id_type, id_val in self.instrument_hints
            ],
        }
        if self.txn_subtype is not None:
            payload["txn_subtype"] = self.txn_subtype
        if self.source_description is not None:
            payload["source_description"] = self.source_description
        if self.suspected_match_txn_id is not None:
            payload["suspected_match_txn_id"] = self.suspected_match_txn_id
        return payload


def _lookup(fields: dict[str, str], *aliases: str) -> str | None:
    lowered = {k.strip().lower().replace(" ", "_"): v for k, v in fields.items()}
    for alias in aliases:
        val = lowered.get(alias)
        if val is not None and val.strip() != "":
            return val.strip()
    return None


def _parse_decimal(raw: str | None, *, default: Decimal | None = None) -> Decimal:
    if raw is None or raw.strip() == "":
        if default is not None:
            return default
        raise InvalidFinancialValueError("Missing required numeric value.")
    cleaned = raw.strip().replace(",", "").replace("₹", "").replace("$", "").strip()
    if not _NUMERIC_CLEAN_RE.match(cleaned):
        raise InvalidFinancialValueError(f"Invalid numeric value {raw!r}.")
    try:
        dec = Decimal(cleaned)
    except InvalidOperation as exc:
        raise InvalidFinancialValueError(f"Invalid Decimal value {raw!r}.") from exc
    if not dec.is_finite():
        raise InvalidFinancialValueError(f"Non-finite numeric value {raw!r}.")
    return dec


def _parse_date(raw: str | None) -> tuple[date | None, datetime | None]:
    if raw is None or not raw.strip():
        return None, None
    val = raw.strip()
    # Try ISO datetime first (e.g. 2026-12-31T10:15:30Z or +05:30)
    if "T" in val or (" " in val and ":" in val):
        try:
            iso = val.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            return dt.date(), dt
        except ValueError:
            pass
    for fmt in _DATE_FMTS:
        try:
            return datetime.strptime(val, fmt).date(), None
        except ValueError:
            continue
    raise InvalidFinancialValueError(f"Unrecognized date format {raw!r}.")


def _normalize_cas_holding_snapshot(raw: ParsedRawRow) -> NormalizedImportRow:
    """Normalize a CAS ``holding_snapshot`` row into ``NormalizedHoldingSnapshot``."""
    fields = raw.raw_fields
    errors: list[dict[str, str]] = []

    stmt_date_raw = _lookup(fields, "statement_date")
    stmt_date: date | None = None
    if not stmt_date_raw:
        errors.append(
            {"code": "MISSING_STATEMENT_DATE", "message": "statement_date is required."}
        )
    else:
        try:
            stmt_date, _ = _parse_date(stmt_date_raw)
        except InvalidFinancialValueError as exc:
            errors.append({"code": "INVALID_STATEMENT_DATE", "message": str(exc)})

    closing_units_raw = _lookup(fields, "closing_units", "units")
    closing_units = _ZERO_QTY
    if not closing_units_raw:
        errors.append(
            {"code": "MISSING_CLOSING_UNITS", "message": "closing_units is required."}
        )
    else:
        try:
            closing_units = quantize_qty(_parse_decimal(closing_units_raw))
            if closing_units < 0:
                errors.append(
                    {
                        "code": "NEGATIVE_CLOSING_UNITS",
                        "message": "closing_units cannot be negative.",
                    }
                )
        except InvalidFinancialValueError as exc:
            errors.append({"code": "INVALID_CLOSING_UNITS", "message": str(exc)})

    def _opt_fiat(key: str) -> Decimal | None:
        val = _lookup(fields, key)
        if val is None:
            return None
        try:
            d = quantize_fiat(_parse_decimal(val))
            if d < 0:
                errors.append(
                    {"code": f"NEGATIVE_{key.upper()}", "message": f"{key} cannot be negative."}
                )
            return d
        except InvalidFinancialValueError as exc:
            errors.append({"code": f"INVALID_{key.upper()}", "message": str(exc)})
            return None

    cost_basis = _opt_fiat("cost_basis")
    market_value = _opt_fiat("market_value")
    nav_raw = _lookup(fields, "nav_or_price")
    nav_val: Decimal | None = None
    if nav_raw is not None:
        try:
            nav_val = quantize_price(_parse_decimal(nav_raw))
            if nav_val < 0:
                errors.append(
                    {"code": "NEGATIVE_NAV", "message": "nav_or_price cannot be negative."}
                )
        except InvalidFinancialValueError as exc:
            errors.append({"code": "INVALID_NAV", "message": str(exc)})

    currency = (_lookup(fields, "currency") or "INR").upper()
    try:
        currency = validate_iso_currency(currency)
    except InvalidFinancialValueError as exc:
        errors.append({"code": "INVALID_CURRENCY", "message": str(exc)})

    isin = _lookup(fields, "isin")
    if isin is not None:
        isin = isin.upper()
        if not _ISIN_STRICT_RE.match(isin):
            errors.append({"code": "INVALID_ISIN", "message": f"Invalid ISIN {isin!r}."})
            isin = None

    amfi_code = _lookup(fields, "amfi_code", "amfi")
    if amfi_code is not None and not amfi_code.isdigit():
        errors.append(
            {"code": "INVALID_AMFI_CODE", "message": f"Invalid AMFI code {amfi_code!r}."}
        )
        amfi_code = None

    hints: list[tuple[str, str]] = []
    if isin:
        hints.append(("isin", isin))
    if amfi_code:
        hints.append(("amfi_code", amfi_code))
    if not hints:
        errors.append(
            {
                "code": "MISSING_INSTRUMENT_IDENTIFIER",
                "message": "CAS holding snapshot requires a valid ISIN or AMFI code.",
            }
        )

    ext_key = _lookup(fields, "external_position_key") or f"row:{raw.row_number}"
    raw_scheme = _lookup(fields, "scheme_or_security_name") or "Unknown Scheme"
    safe_scheme = sanitize_import_description(raw_scheme, max_len=160)
    txn_subtype = _lookup(fields, "txn_subtype")
    raw_desc = _lookup(fields, "source_description")
    safe_desc = sanitize_import_description(raw_desc) if raw_desc is not None else None
    snap = (
        NormalizedHoldingSnapshot(
            row_number=raw.row_number,
            cas_source=_lookup(fields, "cas_source") or raw.source_type,
            statement_date=stmt_date or date(1970, 1, 1),
            folio_number=_lookup(fields, "folio_number"),
            depository_account_ref=_lookup(fields, "depository_account_ref"),
            external_position_key=ext_key,
            scheme_or_security_name=safe_scheme,
            isin=isin,
            amfi_code=amfi_code,
            closing_units=closing_units,
            cost_basis=cost_basis,
            market_value=market_value,
            nav_or_price=nav_val,
            currency=currency,
        )
        if not errors
        else None
    )

    row = NormalizedImportRow(
        row_number=raw.row_number,
        record_kind="holding_snapshot",
        txn_type=None,
        trade_date=None,
        execution_timestamp_utc=None,
        currency=currency,
        quantity=closing_units,
        unit_price=nav_val or _ZERO_PRICE,
        gross_amount=market_value or _ZERO_FIAT,
        fees_amount=_ZERO_FIAT,
        taxes_amount=_ZERO_FIAT,
        net_amount=market_value or _ZERO_FIAT,
        external_ref_id=ext_key,
        instrument_hints=hints,
        instrument_id=None,
        validation_errors=errors,
        txn_subtype=txn_subtype,
        source_description=safe_desc,
        statement_date=stmt_date,
        snapshot_payload=snap,
    )
    if not row.is_valid:
        row.status = "INVALID"
    return row


def normalize_parsed_row(raw: ParsedRawRow) -> NormalizedImportRow:
    """Normalize a ``ParsedRawRow`` into a ``NormalizedImportRow`` with strict Decimal/date rules."""
    fields = raw.raw_fields
    errors: list[dict[str, str]] = []

    raw_kind = (_lookup(fields, "record_kind", "kind") or "").lower()
    if raw_kind == "holding_snapshot" and raw.source_type in _CAS_SOURCES_SET:
        return _normalize_cas_holding_snapshot(raw)
    raw_type = (
        _lookup(
            fields,
            "txn_type",
            "transaction_type",
            "type",
            "action",
            "order_type",
            "buy_sell",
        )
        or ""
    ).lower()

    record_kind = "unknown"
    txn_type: str | None = None

    if raw_kind != "":
        if raw_kind == "unknown":
            errors.append(
                {
                    "code": "EXPLICIT_UNKNOWN_RECORD_KIND",
                    "message": "Explicit record_kind='unknown' is non-committable and always INVALID.",
                }
            )
        elif raw_kind not in RECORD_KIND_WORKFLOW_MATRIX:
            errors.append(
                {
                    "code": "UNSUPPORTED_RECORD_KIND",
                    "message": f"Unsupported explicit record_kind {raw_kind!r}.",
                }
            )
        else:
            record_kind = raw_kind
            if raw_kind in {"transaction", "dividend"}:
                mapped = _LABEL_TO_KIND_AND_TYPE.get(raw_type)
                if mapped is not None:
                    _, txn_type = mapped
                elif raw_type.upper() in {t.value for t in FORBIDDEN_IMPORT_TXN_TYPES}:
                    errors.append(
                        {
                            "code": "FORBIDDEN_IMPORT_TXN_TYPE",
                            "message": f"Transaction type {raw_type.upper()} cannot be imported directly.",
                        }
                    )
                elif raw_type.upper() in {t.value for t in CORPORATE_ACTION_IMPORT_TYPES}:
                    record_kind = "corporate_action"
                    txn_type = raw_type.upper()
                else:
                    errors.append(
                        {
                            "code": "UNKNOWN_RECORD_KIND_OR_TXN_TYPE",
                            "message": f"Unsupported transaction type {raw_type!r}.",
                        }
                    )
            elif raw_kind == "corporate_action":
                mapped_ca = _LABEL_TO_KIND_AND_TYPE.get(raw_type)
                if (
                    mapped_ca is not None
                    and mapped_ca[0] == "corporate_action"
                    and mapped_ca[1] in {t.value for t in CORPORATE_ACTION_IMPORT_TYPES}
                ):
                    txn_type = mapped_ca[1]
                elif raw_type.upper() in {t.value for t in CORPORATE_ACTION_IMPORT_TYPES}:
                    txn_type = raw_type.upper()
                else:
                    errors.append(
                        {
                            "code": "WORKFLOW_MATRIX_VIOLATION",
                            "message": (
                                f"Unsupported corporate_action type {raw_type!r}; "
                                "allowed: SPLIT, BONUS, MERGER, REINVESTMENT."
                            ),
                        }
                    )
    else:
        mapped = _LABEL_TO_KIND_AND_TYPE.get(raw_type)
        if mapped is not None:
            record_kind, txn_type = mapped
        elif raw_type.upper() in {t.value for t in FORBIDDEN_IMPORT_TXN_TYPES}:
            errors.append(
                {
                    "code": "FORBIDDEN_IMPORT_TXN_TYPE",
                    "message": f"Transaction type {raw_type.upper()} cannot be imported directly.",
                }
            )
        else:
            errors.append(
                {
                    "code": "UNKNOWN_RECORD_KIND_OR_TXN_TYPE",
                    "message": f"Unrecognized record/transaction type {raw_type!r}.",
                }
            )

    # Enforce matrix rule for transaction/dividend/corporate_action
    if record_kind in {"transaction", "dividend", "corporate_action"}:
        allowed = RECORD_KIND_WORKFLOW_MATRIX[record_kind]["allowed_txn_types"]
        if txn_type is None or txn_type not in {t.value for t in allowed}:
            if not any(e["code"] == "WORKFLOW_MATRIX_VIOLATION" for e in errors):
                errors.append(
                    {
                        "code": "WORKFLOW_MATRIX_VIOLATION",
                        "message": f"{txn_type!r} is not permitted for record_kind={record_kind}.",
                    }
                )

    # Date / Timestamp
    raw_date = _lookup(
        fields,
        "trade_date",
        "date",
        "execution_date",
        "execution_timestamp",
        "as_of_date",
        "statement_date",
    )
    trade_date: date | None = None
    exec_ts: datetime | None = None
    try:
        trade_date, exec_ts = _parse_date(raw_date)
        if trade_date is None:
            errors.append({"code": "MISSING_DATE", "message": "Trade/statement date is required."})
    except InvalidFinancialValueError as exc:
        errors.append({"code": "INVALID_DATE", "message": str(exc)})

    raw_exec_ts = _lookup(fields, "execution_timestamp", "timestamp", "executed_at")
    if raw_exec_ts and exec_ts is None:
        try:
            _, exec_ts = _parse_date(raw_exec_ts)
        except InvalidFinancialValueError as exc:
            errors.append({"code": "INVALID_TIMESTAMP", "message": str(exc)})

    # Currency
    raw_currency = _lookup(fields, "currency", "ccy")
    currency: str | None = None
    if raw_currency is not None:
        try:
            currency = validate_iso_currency(raw_currency.upper(), field_name="currency")
        except InvalidFinancialValueError as exc:
            errors.append({"code": "INVALID_CURRENCY", "message": str(exc)})
    elif raw.source_type in _INR_DEFAULT_SOURCES:
        currency = "INR"
    else:
        errors.append({"code": "MISSING_CURRENCY", "message": "Currency is required."})

    # Numeric fields
    qty = _ZERO_QTY
    unit_price = _ZERO_PRICE
    gross_amount = _ZERO_FIAT
    fees_amount = _ZERO_FIAT
    taxes_amount = _ZERO_FIAT
    net_amount = _ZERO_FIAT

    try:
        qty_raw = _lookup(fields, "quantity", "qty", "units", "shares")
        qty = quantize_qty(_parse_decimal(qty_raw, default=Decimal("0")))
        if qty < 0:
            errors.append({"code": "NEGATIVE_QUANTITY", "message": "Quantity must be non-negative."})
    except InvalidFinancialValueError as exc:
        errors.append({"code": "INVALID_QUANTITY", "message": str(exc)})

    try:
        price_raw = _lookup(fields, "unit_price", "price", "avg_price", "nav", "rate")
        unit_price = quantize_price(_parse_decimal(price_raw, default=Decimal("0")))
        if unit_price < 0:
            errors.append({"code": "NEGATIVE_PRICE", "message": "Unit price must be non-negative."})
    except InvalidFinancialValueError as exc:
        errors.append({"code": "INVALID_PRICE", "message": str(exc)})

    try:
        fees_raw = _lookup(fields, "fees", "fee", "brokerage", "charges")
        fees_amount = quantize_fiat(_parse_decimal(fees_raw, default=Decimal("0")))
        if fees_amount < 0:
            errors.append({"code": "NEGATIVE_FEES", "message": "Fees must be non-negative."})
    except InvalidFinancialValueError as exc:
        errors.append({"code": "INVALID_FEES", "message": str(exc)})

    try:
        tax_raw = _lookup(fields, "taxes", "tax", "stt", "tds")
        taxes_amount = quantize_fiat(_parse_decimal(tax_raw, default=Decimal("0")))
        if taxes_amount < 0:
            errors.append({"code": "NEGATIVE_TAXES", "message": "Taxes must be non-negative."})
    except InvalidFinancialValueError as exc:
        errors.append({"code": "INVALID_TAXES", "message": str(exc)})

    try:
        gross_raw = _lookup(fields, "gross_amount", "amount", "value", "total_value")
        net_raw = _lookup(fields, "net_amount", "net_value", "settlement_amount")
        if gross_raw is not None:
            gross_amount = quantize_fiat(_parse_decimal(gross_raw))
        elif qty > 0 and unit_price > 0:
            gross_amount = quantize_fiat(qty * unit_price)

        if net_raw is not None:
            net_amount = quantize_fiat(_parse_decimal(net_raw))
        elif gross_raw is not None or (qty > 0 and unit_price > 0):
            if txn_type == TxnType.BUY.value:
                net_amount = quantize_fiat(gross_amount + fees_amount + taxes_amount)
            elif txn_type in {TxnType.SELL.value, TxnType.DIVIDEND.value, TxnType.INTEREST.value}:
                net_amount = quantize_fiat(gross_amount - fees_amount - taxes_amount)
            else:
                net_amount = gross_amount

        if gross_amount < 0 or net_amount < 0:
            errors.append({"code": "NEGATIVE_AMOUNT", "message": "Amounts must be non-negative."})
    except InvalidFinancialValueError as exc:
        errors.append({"code": "INVALID_AMOUNT", "message": str(exc)})

    # Instrument hints in priority order
    hints: list[tuple[str, str]] = []
    hint_specs: tuple[tuple[str, tuple[str, ...]], ...] = (
        (("isin", ("isin",)), ("amfi_code", ("amfi_code", "amfi")))
        if raw.source_type in _CAS_SOURCES_SET
        else (
            ("isin", ("isin",)),
            ("amfi_code", ("amfi_code", "amfi")),
            ("groww_symbol", ("groww_symbol",)),
            ("nse_symbol", ("nse_symbol",)),
            ("bse_scrip", ("bse_scrip",)),
            ("yahoo_ticker", ("yahoo_ticker",)),
            ("rta_code", ("rta_code",)),
            ("coingecko_id", ("coingecko_id",)),
            ("canonical_symbol", ("symbol", "ticker", "stock_symbol", "scheme_name", "instrument")),
        )
    )
    for hint_type, aliases in hint_specs:
        val = _lookup(fields, *aliases)
        if val:
            hints.append((hint_type, val))

    if txn_type in _ASSET_REQUIRING_TXN_TYPES and not hints:
        errors.append(
            {
                "code": "MISSING_INSTRUMENT_IDENTIFIER",
                "message": f"Instrument identifier is required for {txn_type}.",
            }
        )

    ext_ref = _lookup(
        fields, "external_ref_id", "order_id", "trade_id", "exchange_order_id", "ref_id"
    )
    if ext_ref is not None and len(ext_ref) > 120:
        errors.append(
            {
                "code": "EXTERNAL_REF_TOO_LONG",
                "message": "external_ref_id exceeds maximum length of 120 characters.",
            }
        )
        ext_ref = None

    txn_subtype = _lookup(fields, "txn_subtype")
    raw_desc = _lookup(fields, "source_description")
    source_description = (
        sanitize_import_description(raw_desc) if raw_desc is not None else None
    )

    row = NormalizedImportRow(
        row_number=raw.row_number,
        record_kind=record_kind,
        txn_type=txn_type,
        trade_date=trade_date,
        execution_timestamp_utc=exec_ts,
        currency=currency,
        quantity=qty,
        unit_price=unit_price,
        gross_amount=gross_amount,
        fees_amount=fees_amount,
        taxes_amount=taxes_amount,
        net_amount=net_amount,
        external_ref_id=ext_ref,
        instrument_hints=hints,
        instrument_id=None,
        validation_errors=errors,
        txn_subtype=txn_subtype,
        source_description=source_description,
    )
    if not row.is_valid:
        row.status = "INVALID"
    return row
