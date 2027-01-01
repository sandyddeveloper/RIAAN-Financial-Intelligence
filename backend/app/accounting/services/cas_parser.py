"""Versioned, deterministic CAS PDF parsers (CAMS, KFintech, NSDL/CDSL).

All parsers operate strictly on in-memory extracted page text (produced by
``pdf_worker.extract_pdf_pages_isolated``), enforce strict Indian/Western/ungrouped
Decimal formatting, strip PII (PAN, email, phone, address), and reject unknown or
empty statement layouts.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol

from app.accounting.errors import InvalidFinancialValueError
from app.accounting.services.import_parsers import ParsedRawRow
from app.core.logging import redact_text

# Strict numeric grouping patterns (never strip commas indiscriminately).
_INDIAN_GROUPED_RE = re.compile(r"^\d{1,3}(?:,\d{2})*,\d{3}(?:\.\d+)?$")
_WESTERN_GROUPED_RE = re.compile(r"^\d{1,3}(?:,\d{3})+(?:\.\d+)?$")
_UNGROUPED_NUM_RE = re.compile(r"^\d+(?:\.\d+)?$")

_ISIN_RE = re.compile(r"\b(IN[A-Z0-9]{10})\b")
_AMFI_RE = re.compile(r"\bAMFI\s*(?:Code|ID)?\s*[:#-]?\s*(\d{5,7})\b", re.IGNORECASE)
_PERIOD_RE = re.compile(
    r"(\d{2}-[A-Za-z]{3}-\d{4}|\d{2}/\d{2}/\d{4}|\d{4}-\d{2}-\d{2})"
    r"\s+(?:to|TO|-)\s+"
    r"(\d{2}-[A-Za-z]{3}-\d{4}|\d{2}/\d{2}/\d{4}|\d{4}-\d{2}-\d{2})"
)
_FOLIO_RE = re.compile(r"Folio\s*No\.?\s*[:#-]?\s*([A-Za-z0-9/\-]+)", re.IGNORECASE)
_DP_CLIENT_RE = re.compile(
    r"DP\s*ID\s*[:#-]?\s*([A-Za-z0-9]+).*?Client\s*ID\s*[:#-]?\s*([A-Za-z0-9]+)",
    re.IGNORECASE,
)
_CLOSING_UNITS_RE = re.compile(
    r"Closing\s+Unit\s+Balance\s*[:#-]?\s*([(\d,.\-+)]+)", re.IGNORECASE
)
_COST_VALUE_RE = re.compile(
    r"(?:Total\s+)?Cost\s+Value\s*[:#-]?\s*(?:INR|Rs\.?)?\s*([(\d,.\-+)]+)", re.IGNORECASE
)
_MARKET_VALUE_RE = re.compile(
    r"(?:Market\s+Value|Valuation)(?:\s+on\s+(\d{2}-[A-Za-z]{3}-\d{4}|\d{2}/\d{2}/\d{4}|\d{4}-\d{2}-\d{2}))?\s*[:#-]?\s*(?:INR|Rs\.?)?\s*([(\d,.\-+)]+)",
    re.IGNORECASE,
)
_NAV_RE = re.compile(r"NAV(?:\s+on\s+[^:]+)?\s*[:#-]?\s*(?:INR|Rs\.?)?\s*([(\d,.\-+)]+)", re.IGNORECASE)

_CAS_DATE_FMTS: tuple[str, ...] = ("%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y")
_DATE_PREFIX_RE = re.compile(
    r"^(\d{2}-[A-Za-z]{3}-\d{4}|\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{4}|\d{2}-\d{2}-\d{4})\s+(.+)$"
)
_PII_PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
_PII_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PII_PHONE_RE = re.compile(r"\b(?:\+91[-\s]?)?[6-9]\d{9}\b")


def parse_cas_decimal(
    raw: str, *, allow_negative: bool = True, field_name: str = "numeric_value"
) -> Decimal:
    """Strictly parse Indian-grouped, Western-grouped, or ungrouped numbers into Decimal."""
    s = raw.strip()
    if not s:
        raise InvalidFinancialValueError(f"Empty CAS {field_name}.")

    is_negative = False
    if s.startswith("(") and s.endswith(")"):
        if not allow_negative:
            raise InvalidFinancialValueError(
                f"Negative parenthesized value not permitted for {field_name}."
            )
        is_negative = True
        s = s[1:-1].strip()
        if not s or s[0] in {"+", "-"}:
            raise InvalidFinancialValueError(f"Malformed signed value for {field_name}: {raw!r}.")
    elif s[0] in {"+", "-"}:
        if s[0] == "-":
            if not allow_negative:
                raise InvalidFinancialValueError(
                    f"Negative value not permitted for {field_name}."
                )
            is_negative = True
        s = s[1:].strip()

    if not (
        _INDIAN_GROUPED_RE.match(s)
        or _WESTERN_GROUPED_RE.match(s)
        or _UNGROUPED_NUM_RE.match(s)
    ):
        raise InvalidFinancialValueError(
            f"Malformed numeric grouping for {field_name}: {raw!r}."
        )

    val = Decimal(s.replace(",", ""))
    return -val if is_negative and val != Decimal("0") else val


def parse_cas_date(raw: str, *, field_name: str = "date") -> date:
    """Parse unambiguous CAS date formats into a calendar ``date``."""
    s = raw.strip()
    for fmt in _CAS_DATE_FMTS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise InvalidFinancialValueError(f"Invalid or ambiguous CAS {field_name}: {raw!r}.")


def sanitize_cas_description(raw: str, *, max_len: int = 200) -> str:
    """Remove PAN/email/phone/secret patterns from a CAS description string."""
    cleaned = _PII_PAN_RE.sub("[PAN_REDACTED]", raw)
    cleaned = _PII_EMAIL_RE.sub("[EMAIL_REDACTED]", cleaned)
    cleaned = _PII_PHONE_RE.sub("[PHONE_REDACTED]", cleaned)
    cleaned = redact_text(cleaned)
    return " ".join(cleaned.split())[:max_len]


def mask_folio_or_account(raw: str) -> str:
    """Mask folio or demat account numbers while preserving a short trailing suffix."""
    cleaned = re.sub(r"\s+", "", raw.strip())
    if len(cleaned) <= 4:
        return "****"
    return f"****{cleaned[-4:]}"


def build_external_position_key(*, source_type: str, isin: str, account_ref: str) -> str:
    """Build a deterministic, PII-free position key for CAS reconciliation."""
    digest = hashlib.sha256(f"{source_type}:{isin}:{account_ref}".encode("utf-8")).hexdigest()[:12]
    return f"{source_type}:{isin}:{digest}"


def classify_cas_transaction_label(description: str) -> tuple[str, str, str | None]:
    """Map CAS transaction descriptions to ``(record_kind, txn_type, txn_subtype)``."""
    desc = " ".join(description.lower().split())

    if "idcw reinvest" in desc or "dividend reinvest" in desc:
        return ("corporate_action", "REINVESTMENT", "idcw_reinvest")
    if "idcw payout" in desc or "dividend payout" in desc or "dividend paid" in desc:
        return ("dividend", "DIVIDEND", "idcw_payout")
    if "merger" in desc or "scheme consolidation" in desc or "consolidation" in desc:
        return ("corporate_action", "MERGER", "merger")
    if "bonus" in desc:
        return ("corporate_action", "BONUS", "bonus")
    if "switch in" in desc or "switch-in" in desc:
        return ("transaction", "BUY", "switch_in")
    if "switch out" in desc or "switch-out" in desc:
        return ("transaction", "SELL", "switch_out")
    if "stamp duty" in desc:
        return ("transaction", "TAX", "stamp_duty")
    if "stt" in desc or "securities transaction tax" in desc:
        return ("transaction", "TAX", "stt")
    if "exit load" in desc or "charges" in desc or "amc" in desc or "fee" in desc:
        return ("transaction", "FEES", "charges")
    if "sip" in desc or "systematic investment" in desc:
        return ("transaction", "BUY", "sip")
    if "purchase" in desc or "buy" in desc:
        return ("transaction", "BUY", "purchase")
    if "redemption" in desc or "sell" in desc or "sale" in desc:
        return ("transaction", "SELL", "redemption")

    return ("unknown", "", None)


@dataclass(frozen=True)
class CasParseResult:
    """Output of a versioned CAS parser."""

    parser_version: str
    statement_from: date | None
    statement_to: date | None
    rows: list[ParsedRawRow]


class CasParserStrategy(Protocol):
    parser_version: str
    source_type: str

    def parse_pages(self, pages: list[str]) -> CasParseResult: ...


def _extract_statement_period(full_text: str) -> tuple[date | None, date | None]:
    match = _PERIOD_RE.search(full_text)
    if match is None:
        return None, None
    d_from = parse_cas_date(match.group(1), field_name="statement_from")
    d_to = parse_cas_date(match.group(2), field_name="statement_to")
    if d_to < d_from:
        raise InvalidFinancialValueError(
            "CAS statement_to date cannot be earlier than statement_from date."
        )
    return d_from, d_to


def _parse_rta_cas_pages(
    *,
    pages: list[str],
    source_type: str,
    parser_version: str,
) -> CasParseResult:
    """Parse CAMS/KFintech RTA Mutual Fund CAS pages into structured rows."""
    full_text = "\n".join(pages)
    stmt_from, stmt_to = _extract_statement_period(full_text)

    rows: list[ParsedRawRow] = []
    row_num = 1
    current_folio_raw: str | None = None
    current_folio_masked: str | None = None
    current_isin: str | None = None
    current_amfi: str | None = None
    current_scheme: str | None = None

    pending_units: Decimal | None = None
    pending_cost: Decimal | None = None
    pending_mkt: Decimal | None = None
    pending_nav: Decimal | None = None
    pending_val_date: date | None = stmt_to

    def _flush_snapshot() -> None:
        nonlocal row_num, pending_units, pending_cost, pending_mkt, pending_nav, pending_val_date
        if pending_units is None:
            return
        if current_isin is None and current_amfi is None:
            raise InvalidFinancialValueError(
                "CAS holding snapshot missing required ISIN or AMFI identifier."
            )
        snap_date = pending_val_date or stmt_to
        if snap_date is None:
            raise InvalidFinancialValueError(
                "CAS holding snapshot missing statement_date / valuation date."
            )
        acct_ref = current_folio_raw or "DEFAULT_FOLIO"
        ext_key = build_external_position_key(
            source_type=source_type,
            isin=current_isin or f"AMFI_{current_amfi}",
            account_ref=acct_ref,
        )
        fields: dict[str, str] = {
            "record_kind": "holding_snapshot",
            "cas_source": source_type,
            "statement_date": snap_date.isoformat(),
            "folio_number": current_folio_masked or "****",
            "external_position_key": ext_key,
            "scheme_or_security_name": sanitize_cas_description(
                current_scheme or "Unknown Scheme", max_len=160
            ),
            "closing_units": str(pending_units),
            "currency": "INR",
        }
        if current_isin:
            fields["isin"] = current_isin
        if current_amfi:
            fields["amfi_code"] = current_amfi
        if pending_cost is not None:
            fields["cost_basis"] = str(pending_cost)
        if pending_mkt is not None:
            fields["market_value"] = str(pending_mkt)
        if pending_nav is not None:
            fields["nav_or_price"] = str(pending_nav)

        rows.append(ParsedRawRow(row_number=row_num, raw_fields=fields, source_type=source_type))
        row_num += 1
        pending_units = None
        pending_cost = None
        pending_mkt = None
        pending_nav = None
        pending_val_date = stmt_to

    for raw_line in full_text.splitlines():
        line = " ".join(raw_line.split())
        if not line:
            continue

        folio_match = _FOLIO_RE.search(line)
        if folio_match:
            _flush_snapshot()
            current_folio_raw = folio_match.group(1).strip()
            current_folio_masked = mask_folio_or_account(current_folio_raw)
            continue

        isin_match = _ISIN_RE.search(line)
        if isin_match and ("ISIN" in line.upper() or not _DATE_PREFIX_RE.match(line)):
            _flush_snapshot()
            current_isin = isin_match.group(1).upper()
            amfi_match = _AMFI_RE.search(line)
            current_amfi = amfi_match.group(1) if amfi_match else None
            scheme_part = line.split("ISIN", 1)[0].strip(" -:|")
            if scheme_part:
                current_scheme = scheme_part
            continue

        date_match = _DATE_PREFIX_RE.match(line)
        if date_match:
            txn_date = parse_cas_date(date_match.group(1), field_name="trade_date")
            rest = date_match.group(2).lstrip(" |").strip()
            parts = [p.strip() for p in rest.split("|")] if "|" in rest else rest.rsplit(None, 4)
            if len(parts) >= 4:
                desc = parts[0]
                amt_raw, units_raw, price_raw = parts[1], parts[2], parts[3]
                rec_kind, txn_type, txn_subtype = classify_cas_transaction_label(desc)
                safe_desc = sanitize_cas_description(desc)
                amt_dec = parse_cas_decimal(amt_raw, allow_negative=True, field_name="amount")
                units_dec = parse_cas_decimal(units_raw, allow_negative=True, field_name="units")
                price_dec = parse_cas_decimal(price_raw, allow_negative=False, field_name="price")

                row_fields: dict[str, str] = {
                    "record_kind": rec_kind,
                    "txn_type": txn_type or safe_desc,
                    "trade_date": txn_date.isoformat(),
                    "quantity": str(abs(units_dec)),
                    "unit_price": str(price_dec),
                    "gross_amount": str(abs(amt_dec)),
                    "net_amount": str(abs(amt_dec)),
                    "currency": "INR",
                    "source_description": safe_desc,
                }
                if txn_subtype:
                    row_fields["txn_subtype"] = txn_subtype
                if current_isin:
                    row_fields["isin"] = current_isin
                if current_amfi:
                    row_fields["amfi_code"] = current_amfi
                if current_folio_masked:
                    row_fields["folio_number"] = current_folio_masked
                rows.append(
                    ParsedRawRow(
                        row_number=row_num, raw_fields=row_fields, source_type=source_type
                    )
                )
                row_num += 1
                continue

        units_match = _CLOSING_UNITS_RE.search(line)
        if units_match:
            pending_units = parse_cas_decimal(
                units_match.group(1), allow_negative=False, field_name="closing_units"
            )
        cost_match = _COST_VALUE_RE.search(line)
        if cost_match:
            pending_cost = parse_cas_decimal(
                cost_match.group(1), allow_negative=False, field_name="cost_basis"
            )
        mkt_match = _MARKET_VALUE_RE.search(line)
        if mkt_match:
            if mkt_match.group(1):
                pending_val_date = parse_cas_date(mkt_match.group(1), field_name="statement_date")
            pending_mkt = parse_cas_decimal(
                mkt_match.group(2), allow_negative=False, field_name="market_value"
            )
        nav_match = _NAV_RE.search(line)
        if nav_match:
            pending_nav = parse_cas_decimal(
                nav_match.group(1), allow_negative=False, field_name="nav_or_price"
            )

    _flush_snapshot()
    if not rows:
        raise InvalidFinancialValueError(
            f"CAS PDF ({source_type}) yielded zero recognizable transaction or holding rows."
        )
    return CasParseResult(
        parser_version=parser_version,
        statement_from=stmt_from,
        statement_to=stmt_to,
        rows=rows,
    )


class CamsCasParser:
    """Versioned parser for CAMS Consolidated Account Statement PDFs."""

    parser_version = "cas_cams_v1"
    source_type = "cas_cams"

    def parse_pages(self, pages: list[str]) -> CasParseResult:
        full_upper = "\n".join(pages).upper()
        if "CAMS" not in full_upper and "COMPUTER AGE MANAGEMENT" not in full_upper:
            raise InvalidFinancialValueError(
                "Unrecognized CAS layout: expected CAMS Consolidated Account Statement markers."
            )
        if "NSDL" in full_upper or "CDSL" in full_upper:
            raise InvalidFinancialValueError(
                "Statement contains depository (NSDL/CDSL) markers; select source_type='cas_nsdl_cdsl'."
            )
        return _parse_rta_cas_pages(
            pages=pages, source_type=self.source_type, parser_version=self.parser_version
        )


class KfintechCasParser:
    """Versioned parser for KFintech Consolidated Account Statement PDFs."""

    parser_version = "cas_kfintech_v1"
    source_type = "cas_kfintech"

    def parse_pages(self, pages: list[str]) -> CasParseResult:
        full_upper = "\n".join(pages).upper()
        if "KFINTECH" not in full_upper and "KARVY" not in full_upper:
            raise InvalidFinancialValueError(
                "Unrecognized CAS layout: expected KFintech Consolidated Account Statement markers."
            )
        if "NSDL" in full_upper or "CDSL" in full_upper:
            raise InvalidFinancialValueError(
                "Statement contains depository (NSDL/CDSL) markers; select source_type='cas_nsdl_cdsl'."
            )
        return _parse_rta_cas_pages(
            pages=pages, source_type=self.source_type, parser_version=self.parser_version
        )


class NsdlCdslCasParser:
    """Versioned parser for NSDL/CDSL Depository CAS PDFs."""

    parser_version = "cas_nsdl_cdsl_v1"
    source_type = "cas_nsdl_cdsl"

    def parse_pages(self, pages: list[str]) -> CasParseResult:
        full_text = "\n".join(pages)
        full_upper = full_text.upper()
        if "NSDL" not in full_upper and "CDSL" not in full_upper:
            raise InvalidFinancialValueError(
                "Unrecognized CAS layout: expected NSDL or CDSL depository markers."
            )

        stmt_from, stmt_to = _extract_statement_period(full_text)
        rows: list[ParsedRawRow] = []
        row_num = 1
        current_dp_ref: str | None = None
        current_acct_raw: str | None = None

        for raw_line in full_text.splitlines():
            line = " ".join(raw_line.split())
            if not line:
                continue

            dp_match = _DP_CLIENT_RE.search(line)
            if dp_match:
                dp_id, client_id = dp_match.group(1).strip(), dp_match.group(2).strip()
                current_acct_raw = f"{dp_id}-{client_id}"
                current_dp_ref = f"{mask_folio_or_account(dp_id)}-{mask_folio_or_account(client_id)}"
                continue

            date_match = _DATE_PREFIX_RE.match(line)
            if date_match and "|" in line:
                txn_date = parse_cas_date(date_match.group(1), field_name="trade_date")
                parts = [p.strip() for p in date_match.group(2).lstrip(" |").split("|")]
                if len(parts) >= 4:
                    isin_m = _ISIN_RE.search(parts[0])
                    desc = parts[1] if len(parts) >= 5 else parts[0]
                    rec_kind, txn_type, txn_subtype = classify_cas_transaction_label(desc)
                    safe_desc = sanitize_cas_description(desc)
                    qty = parse_cas_decimal(
                        parts[-3], allow_negative=True, field_name="quantity"
                    )
                    price = parse_cas_decimal(
                        parts[-2], allow_negative=False, field_name="unit_price"
                    )
                    amt = parse_cas_decimal(
                        parts[-1], allow_negative=True, field_name="amount"
                    )
                    txn_fields: dict[str, str] = {
                        "record_kind": rec_kind,
                        "txn_type": txn_type or safe_desc,
                        "trade_date": txn_date.isoformat(),
                        "quantity": str(abs(qty)),
                        "unit_price": str(price),
                        "gross_amount": str(abs(amt)),
                        "net_amount": str(abs(amt)),
                        "currency": "INR",
                        "source_description": safe_desc,
                    }
                    if txn_subtype:
                        txn_fields["txn_subtype"] = txn_subtype
                    if isin_m:
                        txn_fields["isin"] = isin_m.group(1).upper()
                    rows.append(
                        ParsedRawRow(
                            row_number=row_num, raw_fields=txn_fields, source_type=self.source_type
                        )
                    )
                    row_num += 1
                continue

            isin_match = _ISIN_RE.search(line)
            if isin_match and "|" in line:
                parts = [p.strip() for p in line.split("|")]
                if len(parts) >= 3:
                    isin = isin_match.group(1).upper()
                    sec_name = sanitize_cas_description(parts[1], max_len=160)
                    units = parse_cas_decimal(
                        parts[2], allow_negative=False, field_name="closing_units"
                    )
                    if stmt_to is None:
                        raise InvalidFinancialValueError(
                            "NSDL/CDSL CAS holding snapshot requires a statement period end date."
                        )
                    ext_key = build_external_position_key(
                        source_type=self.source_type,
                        isin=isin,
                        account_ref=current_acct_raw or "DEFAULT_DEMAT",
                    )
                    fields: dict[str, str] = {
                        "record_kind": "holding_snapshot",
                        "cas_source": self.source_type,
                        "statement_date": stmt_to.isoformat(),
                        "external_position_key": ext_key,
                        "depository_account_ref": current_dp_ref or "****",
                        "scheme_or_security_name": sec_name or "Unknown Security",
                        "isin": isin,
                        "closing_units": str(units),
                        "currency": "INR",
                    }
                    if len(parts) >= 4 and parts[3]:
                        fields["market_value"] = str(
                            parse_cas_decimal(
                                parts[3], allow_negative=False, field_name="market_value"
                            )
                        )
                    rows.append(
                        ParsedRawRow(
                            row_number=row_num, raw_fields=fields, source_type=self.source_type
                        )
                    )
                    row_num += 1
                    continue

        if not rows:
            raise InvalidFinancialValueError(
                "CAS PDF (cas_nsdl_cdsl) yielded zero recognizable holding or transaction rows."
            )
        return CasParseResult(
            parser_version=self.parser_version,
            statement_from=stmt_from,
            statement_to=stmt_to,
            rows=rows,
        )


CAS_PARSERS: dict[str, CasParserStrategy] = {
    "cas_cams": CamsCasParser(),
    "cas_kfintech": KfintechCasParser(),
    "cas_nsdl_cdsl": NsdlCdslCasParser(),
}


def parse_cas_pages(*, source_type: str, pages: list[str]) -> CasParseResult:
    """Dispatch extracted PDF pages to the matching versioned CAS parser."""
    parser = CAS_PARSERS.get(source_type)
    if parser is None:
        raise InvalidFinancialValueError(f"Unsupported CAS source_type {source_type!r}.")
    return parser.parse_pages(pages)
