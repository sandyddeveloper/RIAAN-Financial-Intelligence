"""Unit tests for Stage A6.1 CAS PDF parsers, worker isolation, and normalization."""

from __future__ import annotations

import io
from datetime import date
from decimal import Decimal

import pytest
from app.accounting.errors import InvalidFinancialValueError, PdfPasswordError
from app.accounting.services.cas_parser import (
    classify_cas_transaction_label,
    parse_cas_date,
    parse_cas_decimal,
    parse_cas_pages,
)
from app.accounting.services.import_normalization import (
    RECORD_KIND_WORKFLOW_MATRIX,
    normalize_parsed_row,
)
from app.accounting.services.pdf_worker import extract_pdf_pages_isolated
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

pytestmark = pytest.mark.unit


def _make_synthetic_pdf(pages_lines: list[list[str]], *, password: str | None = None) -> bytes:
    """Create a valid synthetic PDF with extractable text using pypdf."""
    writer = PdfWriter()
    font_dict = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font_dict)

    for lines in pages_lines:
        page = writer.add_blank_page(width=612, height=792)
        resources = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        page[NameObject("/Resources")] = resources

        ops: list[str] = ["BT", "/F1 10 Tf", "50 750 Td", "12 TL"]
        for line in lines:
            escaped = (
                line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            )
            ops.append(f"({escaped}) Tj T*")
        ops.append("ET")
        stream = DecodedStreamObject()
        stream.set_data("\n".join(ops).encode("latin-1", errors="replace"))
        page[NameObject("/Contents")] = writer._add_object(stream)

    if password is not None:
        writer.encrypt(password)

    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_cas_decimal_and_date_strict_validation() -> None:
    assert parse_cas_decimal("12,34,567.89") == Decimal("1234567.89")
    assert parse_cas_decimal("1,23,456.7890") == Decimal("123456.7890")
    assert parse_cas_decimal("1,234,567.89") == Decimal("1234567.89")
    assert parse_cas_decimal("1234567.89") == Decimal("1234567.89")
    assert parse_cas_decimal("(1,234.50)", allow_negative=True) == Decimal("-1234.50")

    for bad_num in ("12,34,56.00", "1,2345.00", "12,,34.00", "abc", ""):
        with pytest.raises(InvalidFinancialValueError):
            parse_cas_decimal(bad_num)

    with pytest.raises(InvalidFinancialValueError):
        parse_cas_decimal("(10.00)", allow_negative=False, field_name="closing_units")
    with pytest.raises(InvalidFinancialValueError):
        parse_cas_decimal("-10.00", allow_negative=False, field_name="closing_units")

    assert parse_cas_date("15-Jan-2025") == date(2025, 1, 15)
    assert parse_cas_date("2025-01-15") == date(2025, 1, 15)
    assert parse_cas_date("15/01/2025") == date(2025, 1, 15)
    with pytest.raises(InvalidFinancialValueError):
        parse_cas_date("31-02-2025")


def test_cas_transaction_label_classification_and_subtypes() -> None:
    assert classify_cas_transaction_label("Systematic Investment - SIP") == (
        "transaction",
        "BUY",
        "sip",
    )
    assert classify_cas_transaction_label("Switch-In from Liquid") == (
        "transaction",
        "BUY",
        "switch_in",
    )
    assert classify_cas_transaction_label("Switch Out to Equity") == (
        "transaction",
        "SELL",
        "switch_out",
    )
    assert classify_cas_transaction_label("IDCW Payout") == (
        "dividend",
        "DIVIDEND",
        "idcw_payout",
    )
    assert classify_cas_transaction_label("IDCW Reinvest") == (
        "corporate_action",
        "REINVESTMENT",
        "idcw_reinvest",
    )
    assert classify_cas_transaction_label("Stamp Duty") == (
        "transaction",
        "TAX",
        "stamp_duty",
    )
    assert classify_cas_transaction_label("STT") == ("transaction", "TAX", "stt")
    assert classify_cas_transaction_label("Bonus Units") == (
        "corporate_action",
        "BONUS",
        "bonus",
    )
    assert classify_cas_transaction_label("Scheme Merger") == (
        "corporate_action",
        "MERGER",
        "merger",
    )


def test_pdf_worker_encryption_malformed_and_resource_limits() -> None:
    pdf_enc = _make_synthetic_pdf(
        [["CAMS Consolidated Account Statement", "01-Jan-2025 to 31-Jan-2025"]],
        password="PAN1234567",
    )

    with pytest.raises(PdfPasswordError, match="password-protected"):
        extract_pdf_pages_isolated(data=pdf_enc, password=None)

    with pytest.raises(PdfPasswordError, match="Invalid X-PDF-Password"):
        extract_pdf_pages_isolated(data=pdf_enc, password="WRONG_PASSWORD")

    pages = extract_pdf_pages_isolated(data=pdf_enc, password="PAN1234567")
    assert len(pages) == 1
    assert "CAMS Consolidated Account Statement" in pages[0]

    with pytest.raises(InvalidFinancialValueError, match="malformed|unreadable"):
        extract_pdf_pages_isolated(data=b"%PDF-1.4\ncorrupted-bytes")

    two_page_pdf = _make_synthetic_pdf([["Page 1"], ["Page 2"]])
    with pytest.raises(InvalidFinancialValueError, match="page count"):
        extract_pdf_pages_isolated(data=two_page_pdf, max_pages=1)

    big_text_pdf = _make_synthetic_pdf([["A" * 2048]])
    with pytest.raises(InvalidFinancialValueError, match="extracted text limit"):
        extract_pdf_pages_isolated(data=big_text_pdf, max_page_text_bytes=512)

    with pytest.raises(InvalidFinancialValueError, match="time limit|terminated"):
        extract_pdf_pages_isolated(data=two_page_pdf, timeout_seconds=0.0001)


def test_cams_kfintech_nsdl_parsers_and_pii_stripping() -> None:
    cams_pages = [
        "\n".join(
            [
                "CAMS Consolidated Account Statement",
                "01-Jan-2025 to 31-Jan-2025",
                "PAN: ABCDE1234F Email: user@example.com Mobile: +91 9876543210",
                "Folio No: 91029384/12",
                "Nifty 50 Index Fund - ISIN: INF209K01157 AMFI: 120716",
                "05-Jan-2025 | SIP Purchase ABCDE1234F | 10,000.00 | 100.000 | 100.0000",
                "10-Jan-2025 | Stamp Duty | 0.50 | 0.000 | 1.0000",
                "15-Jan-2025 | IDCW Reinvest | 500.00 | 5.000 | 100.0000",
                "Closing Unit Balance: 105.000",
                "Total Cost Value: 10,500.50",
                "Market Value on 31-Jan-2025: 11,025.00",
            ]
        )
    ]
    cams_res = parse_cas_pages(source_type="cas_cams", pages=cams_pages)
    assert cams_res.parser_version == "cas_cams_v1"
    assert cams_res.statement_from == date(2025, 1, 1)
    assert cams_res.statement_to == date(2025, 1, 31)
    assert len(cams_res.rows) == 4

    # Verify PII is stripped and subtypes are preserved
    norm_rows = [normalize_parsed_row(r) for r in cams_res.rows]
    assert norm_rows[0].txn_type == "BUY"
    assert norm_rows[0].txn_subtype == "sip"
    assert "ABCDE1234F" not in (norm_rows[0].source_description or "")
    assert norm_rows[1].txn_type == "TAX"
    assert norm_rows[1].txn_subtype == "stamp_duty"
    assert norm_rows[2].record_kind == "corporate_action"
    assert norm_rows[2].txn_type == "REINVESTMENT"
    assert norm_rows[2].txn_subtype == "idcw_reinvest"
    assert RECORD_KIND_WORKFLOW_MATRIX["corporate_action"]["committable_to_ledger"] is False

    snap = norm_rows[3]
    assert snap.record_kind == "holding_snapshot"
    assert snap.statement_date == date(2025, 1, 31)
    assert snap.trade_date is None
    assert RECORD_KIND_WORKFLOW_MATRIX["holding_snapshot"]["committable_to_ledger"] is False
    snap_json = snap.to_normalized_json()
    assert snap_json["folio_number"] == "****4/12"
    assert snap_json["closing_units"] == "105.000000000000"
    assert snap_json["cost_basis"] == "10500.500000"
    assert snap_json["market_value"] == "11025.000000"
    assert "ABCDE1234F" not in repr(snap_json)
    assert "user@example.com" not in repr(snap_json)
    assert "9876543210" not in repr(snap_json)

    # Layout mismatch / zero-row rejection
    with pytest.raises(InvalidFinancialValueError):
        parse_cas_pages(source_type="cas_kfintech", pages=cams_pages)

    kfintech_pages = [
        "\n".join(
            [
                "KFINTECH Consolidated Account Statement",
                "01-Jan-2025 to 31-Jan-2025",
                "Folio No: 55443322",
                "Flexi Cap Fund - ISIN: INF846K01EW2",
                "Closing Unit Balance: 1,23,456.7890",
            ]
        )
    ]
    kf_res = parse_cas_pages(source_type="cas_kfintech", pages=kfintech_pages)
    assert kf_res.parser_version == "cas_kfintech_v1"
    assert len(kf_res.rows) == 1

    nsdl_pages = [
        "\n".join(
            [
                "NSDL Consolidated Account Statement",
                "01-Jan-2025 to 31-Jan-2025",
                "DP ID: IN300123 Client ID: 45678901",
                "INE002A01018 | RELIANCE INDUSTRIES LTD | 10.000 | 12,500.00",
                "12-Jan-2025 | INE002A01018 | Purchase | 10.000 | 1,250.00 | 12,500.00",
            ]
        )
    ]
    nsdl_res = parse_cas_pages(source_type="cas_nsdl_cdsl", pages=nsdl_pages)
    assert nsdl_res.parser_version == "cas_nsdl_cdsl_v1"
    assert len(nsdl_res.rows) == 2

    with pytest.raises(InvalidFinancialValueError, match="zero recognizable"):
        parse_cas_pages(
            source_type="cas_cams",
            pages=["CAMS Consolidated Account Statement\n01-Jan-2025 to 31-Jan-2025"],
        )


def test_normalization_sanitizes_source_description_and_preserves_snapshot_metadata() -> None:
    from app.accounting.services.import_parsers import ParsedRawRow

    dirty_desc = (
        "SIP PAN ABCDE1234F email leak@example.com phone +91 9876543210 aadhaar 2345 6789 0123"
    )
    csv_row = ParsedRawRow(
        row_number=1,
        source_type="generic_csv",
        raw_fields={
            "record_kind": "transaction",
            "txn_type": "BUY",
            "txn_subtype": "sip",
            "trade_date": "2025-01-15",
            "quantity": "10",
            "unit_price": "100",
            "gross_amount": "1000",
            "net_amount": "1000",
            "currency": "INR",
            "isin": "INF209K01157",
            "source_description": dirty_desc,
        },
    )
    norm_txn = normalize_parsed_row(csv_row).to_normalized_json()
    for secret in ("ABCDE1234F", "leak@example.com", "9876543210", "2345 6789 0123"):
        assert secret not in norm_txn["source_description"]

    snap_row = ParsedRawRow(
        row_number=2,
        source_type="cas_cams",
        raw_fields={
            "record_kind": "holding_snapshot",
            "cas_source": "cas_cams",
            "statement_date": "2025-01-31",
            "folio_number": "****4/12",
            "external_position_key": "cas_cams:INF209K01157:abc123",
            "scheme_or_security_name": "Nifty 50 Index Fund ABCDE1234F",
            "isin": "INF209K01157",
            "closing_units": "100.000",
            "currency": "INR",
            "txn_subtype": "closing_balance",
            "source_description": dirty_desc,
        },
    )
    norm_snap = normalize_parsed_row(snap_row)
    assert norm_snap.record_kind == "holding_snapshot"
    assert RECORD_KIND_WORKFLOW_MATRIX["holding_snapshot"]["committable_to_ledger"] is False
    snap_json = norm_snap.to_normalized_json()
    assert snap_json["txn_subtype"] == "closing_balance"
    assert "source_description" in snap_json
    for secret in ("ABCDE1234F", "leak@example.com", "9876543210", "2345 6789 0123"):
        assert secret not in snap_json["source_description"]
        assert secret not in snap_json["scheme_or_security_name"]


def test_posix_rlimit_as_sets_hard_limit_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    import multiprocessing
    import os
    import sys
    import types

    from app.accounting.services.pdf_worker import (
        PDF_POSIX_RLIMIT_AS_BYTES,
        _pdf_worker_main,
    )

    recorded_calls: list[tuple[int, tuple[int, int]]] = []
    fake_resource = types.ModuleType("resource")
    fake_resource.RLIMIT_AS = 9  # type: ignore[attr-defined]
    fake_resource.RLIM_INFINITY = -1  # type: ignore[attr-defined]
    fake_resource.getrlimit = lambda _res: (-1, -1)  # type: ignore[attr-defined]
    fake_resource.setrlimit = lambda res, lims: recorded_calls.append((res, lims))  # type: ignore[attr-defined]

    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setitem(sys.modules, "resource", fake_resource)

    ready = multiprocessing.Event()
    ready.set()
    parent_conn, child_conn = multiprocessing.Pipe(duplex=False)
    _pdf_worker_main(
        b"%PDF-1.4\ninvalid",
        None,
        10,
        1024,
        4096,
        256 * 1024 * 1024,
        ready,
        child_conn,
    )
    parent_conn.recv()
    parent_conn.close()

    assert recorded_calls == [(9, (PDF_POSIX_RLIMIT_AS_BYTES, PDF_POSIX_RLIMIT_AS_BYTES))]
