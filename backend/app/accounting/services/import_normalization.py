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

    @property
    def is_valid(self) -> bool:
        return not self.validation_errors and self.record_kind != "unknown"

    def add_error(self, code: str, message: str) -> None:
        self.validation_errors.append({"code": code, "message": message})

    def to_normalized_json(self) -> dict[str, Any]:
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


def normalize_parsed_row(raw: ParsedRawRow) -> NormalizedImportRow:
    """Normalize a ``ParsedRawRow`` into a ``NormalizedImportRow`` with strict Decimal/date rules."""
    fields = raw.raw_fields
    errors: list[dict[str, str]] = []

    raw_kind = (_lookup(fields, "record_kind", "kind") or "").lower()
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
    for hint_type, aliases in (
        ("isin", ("isin",)),
        ("amfi_code", ("amfi_code", "amfi")),
        ("groww_symbol", ("groww_symbol",)),
        ("nse_symbol", ("nse_symbol",)),
        ("bse_scrip", ("bse_scrip",)),
        ("yahoo_ticker", ("yahoo_ticker",)),
        ("rta_code", ("rta_code",)),
        ("coingecko_id", ("coingecko_id",)),
        ("canonical_symbol", ("symbol", "ticker", "stock_symbol", "scheme_name", "instrument")),
    ):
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
    )
    if not row.is_valid:
        row.status = "INVALID"
    return row
