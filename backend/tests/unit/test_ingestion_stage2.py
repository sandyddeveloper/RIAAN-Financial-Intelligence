"""Unit tests for Stage 2 pure parsers, normalization, workflow matrix, and deduplication."""

from __future__ import annotations

import io
import zipfile
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from app.accounting.errors import InvalidFinancialValueError
from app.accounting.services.import_dedup import (
    ExistingLedgerCandidate,
    build_economic_tuple_key,
    classify_batch_duplicates,
    compute_candidate_dedup_hash,
)
from app.accounting.services.import_normalization import (
    ALLOWED_TRANSACTION_IMPORT_TXN_TYPES,
    CORPORATE_ACTION_IMPORT_TYPES,
    FORBIDDEN_IMPORT_TXN_TYPES,
    RECORD_KIND_WORKFLOW_MATRIX,
    normalize_parsed_row,
)
from app.accounting.services.import_parsers import ParsedRawRow, parse_import_bytes
from app.accounting.types import TxnType

pytestmark = pytest.mark.unit


def _make_minimal_xlsx(
    *,
    sheet_xml: str,
    shared_strings: list[str] | None = None,
    styles_xml: str | None = None,
    workbook_xml: str | None = None,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>',
        )
        if workbook_xml is not None:
            zf.writestr("xl/workbook.xml", workbook_xml)
        if styles_xml is not None:
            zf.writestr("xl/styles.xml", styles_xml)
        if shared_strings is not None:
            si_xml = "".join(f"<si><t>{s}</t></si>" for s in shared_strings)
            zf.writestr(
                "xl/sharedStrings.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">{si_xml}</sst>',
            )
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def test_workflow_matrix_to_txn_type_enum_consistency() -> None:
    assert TxnType.FEES in ALLOWED_TRANSACTION_IMPORT_TXN_TYPES
    assert not hasattr(TxnType, "FEE")
    for kind, spec in RECORD_KIND_WORKFLOW_MATRIX.items():
        for t in spec["allowed_txn_types"]:
            assert isinstance(t, TxnType)
        if kind in {"holding_snapshot", "cash_balance", "corporate_action", "unknown"}:
            assert spec["committable_to_ledger"] is False
        else:
            assert spec["committable_to_ledger"] is True
        for forbidden in FORBIDDEN_IMPORT_TXN_TYPES:
            assert forbidden not in spec["allowed_txn_types"]
        if kind == "transaction":
            for ca_type in CORPORATE_ACTION_IMPORT_TYPES:
                assert ca_type not in spec["allowed_txn_types"]


def test_parsers_csv_xlsx_and_cas_and_formula_rejection() -> None:
    csv_bytes = (
        "\ufeffdate,type,isin,quantity,price,fees,taxes,order_id\n"
        "2026-12-30,Buy,INE002A01018,\"1,000\",1250.50,10.00,2.50,ORD-1\n\n"
    ).encode("utf-8")
    rows = parse_import_bytes(source_type="groww_csv", data=csv_bytes)
    assert len(rows) == 1
    assert rows[0].row_number == 2
    assert rows[0].raw_fields["isin"] == "INE002A01018"

    xlsx_bytes = _make_minimal_xlsx(
        shared_strings=["date", "type", "symbol", "quantity", "price", "Buy", "RELIANCE"],
        sheet_xml=(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c>'
            '<c r="C1" t="s"><v>2</v></c><c r="D1" t="s"><v>3</v></c><c r="E1" t="s"><v>4</v></c></row>'
            '<row r="2"><c r="A2" t="inlineStr"><is><t>2026-12-30</t></is></c>'
            '<c r="B2" t="s"><v>5</v></c><c r="C2" t="s"><v>6</v></c>'
            '<c r="D2"><v>5</v></c><c r="E2"><v>2500.25</v></c></row>'
            "</sheetData></worksheet>"
        ),
    )
    xlsx_rows = parse_import_bytes(source_type="generic_xlsx", data=xlsx_bytes)
    assert len(xlsx_rows) == 1
    assert xlsx_rows[0].raw_fields["symbol"] == "RELIANCE"

    bad_xlsx = _make_minimal_xlsx(
        sheet_xml=(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c r="A1"><f>1+1</f><v>2</v></c></row>'
            "</sheetData></worksheet>"
        )
    )
    with pytest.raises(InvalidFinancialValueError, match="formula"):
        parse_import_bytes(source_type="generic_xlsx", data=bad_xlsx)

    for cas_src in ("cas_cams", "cas_kfintech", "cas_nsdl_cdsl"):
        with pytest.raises(InvalidFinancialValueError, match="malformed|unreadable"):
            parse_import_bytes(source_type=cas_src, data=b"%PDF-1.4\n...")

    # Multi-sheet XLSX workbooks must be rejected explicitly rather than silently omitting sheets.
    buf_multi = io.BytesIO()
    with zipfile.ZipFile(buf_multi, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>',
        )
        empty_sheet = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData/></worksheet>"
        )
        zf.writestr("xl/worksheets/sheet1.xml", empty_sheet)
        zf.writestr("xl/worksheets/sheet2.xml", empty_sheet)
    with pytest.raises(InvalidFinancialValueError, match="Multi-sheet XLSX"):
        parse_import_bytes(source_type="generic_xlsx", data=buf_multi.getvalue())


def test_xlsx_1900_and_1904_serial_dates() -> None:
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<numFmts count="1"><numFmt numFmtId="164" formatCode="yyyy-mm-dd"/></numFmts>'
        '<cellXfs count="2">'
        '<xf numFmtId="0"/>'
        '<xf numFmtId="164"/>'
        "</cellXfs></styleSheet>"
    )
    # 1900 system: 46387 = 2026-12-31
    xlsx_1900 = _make_minimal_xlsx(
        styles_xml=styles_xml,
        shared_strings=["date", "type", "symbol", "Buy", "RELIANCE"],
        sheet_xml=(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>2</v></c></row>'
            '<row r="2"><c r="A2" s="1"><v>46387</v></c><c r="B2" t="s"><v>3</v></c><c r="C2" t="s"><v>4</v></c></row>'
            "</sheetData></worksheet>"
        ),
    )
    rows_1900 = parse_import_bytes(source_type="generic_xlsx", data=xlsx_1900)
    assert rows_1900[0].raw_fields["date"] == "2026-12-31"

    # 1904 system: 44925 = 2026-12-31
    wb_1904 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<workbookPr date1904="1"/></workbook>'
    )
    xlsx_1904 = _make_minimal_xlsx(
        workbook_xml=wb_1904,
        styles_xml=styles_xml,
        shared_strings=["date", "type", "symbol", "Buy", "RELIANCE"],
        sheet_xml=(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>2</v></c></row>'
            '<row r="2"><c r="A2" s="1"><v>44925</v></c><c r="B2" t="s"><v>3</v></c><c r="C2" t="s"><v>4</v></c></row>'
            "</sheetData></worksheet>"
        ),
    )
    rows_1904 = parse_import_bytes(source_type="generic_xlsx", data=xlsx_1904)
    assert rows_1904[0].raw_fields["date"] == "2026-12-31"


def test_normalization_decimal_precision_and_workflow_routing() -> None:
    buy = normalize_parsed_row(
        ParsedRawRow(
            row_number=2,
            source_type="groww_csv",
            raw_fields={
                "date": "2026-12-30",
                "type": "Buy",
                "isin": "INE002A01018",
                "quantity": "10",
                "price": "1500.25",
                "fees": "15.00",
                "taxes": "5.00",
            },
        )
    )
    assert buy.is_valid
    assert buy.record_kind == "transaction"
    assert buy.txn_type == "BUY"
    assert buy.currency == "INR"
    assert buy.gross_amount == Decimal("15002.500000")
    assert buy.net_amount == Decimal("15022.500000")
    payload = buy.to_normalized_json()
    assert all(not isinstance(v, float) for v in payload.values())

    split = normalize_parsed_row(
        ParsedRawRow(
            row_number=3,
            source_type="groww_csv",
            raw_fields={"date": "2026-12-30", "type": "Split", "symbol": "INFY"},
        )
    )
    assert split.is_valid
    assert split.record_kind == "corporate_action"

    adj = normalize_parsed_row(
        ParsedRawRow(
            row_number=4,
            source_type="generic_csv",
            raw_fields={"date": "2026-12-30", "type": "ADJUSTMENT", "currency": "INR"},
        )
    )
    assert not adj.is_valid
    assert any(e["code"] == "FORBIDDEN_IMPORT_TXN_TYPE" for e in adj.validation_errors)

    bad_ca = normalize_parsed_row(
        ParsedRawRow(
            row_number=5,
            source_type="generic_csv",
            raw_fields={
                "date": "2026-12-30",
                "record_kind": "corporate_action",
                "type": "ARBITRARY_CA",
                "currency": "INR",
            },
        )
    )
    assert not bad_ca.is_valid
    assert any(e["code"] == "WORKFLOW_MATRIX_VIOLATION" for e in bad_ca.validation_errors)

    overlong_ref = normalize_parsed_row(
        ParsedRawRow(
            row_number=6,
            source_type="groww_csv",
            raw_fields={
                "date": "2026-12-30",
                "type": "Buy",
                "isin": "INE002A01018",
                "quantity": "1",
                "price": "100.00",
                "external_ref_id": "X" * 121,
            },
        )
    )
    assert not overlong_ref.is_valid
    assert overlong_ref.external_ref_id is None
    assert any(e["code"] == "EXTERNAL_REF_TOO_LONG" for e in overlong_ref.validation_errors)

    explicit_unknown = normalize_parsed_row(
        ParsedRawRow(
            row_number=7,
            source_type="groww_csv",
            raw_fields={
                "date": "2026-12-30",
                "record_kind": "unknown",
                "type": "Buy",
                "isin": "INE002A01018",
                "quantity": "1",
                "price": "100.00",
            },
        )
    )
    assert explicit_unknown.record_kind == "unknown"
    assert not explicit_unknown.is_valid
    assert explicit_unknown.status == "INVALID"
    assert any(
        e["code"] == "EXPLICIT_UNKNOWN_RECORD_KIND"
        for e in explicit_unknown.validation_errors
    )

    arbitrary_kind = normalize_parsed_row(
        ParsedRawRow(
            row_number=8,
            source_type="groww_csv",
            raw_fields={
                "date": "2026-12-30",
                "record_kind": "custom_unsupported",
                "type": "Buy",
                "isin": "INE002A01018",
                "quantity": "1",
                "price": "100.00",
            },
        )
    )
    assert arbitrary_kind.record_kind == "unknown"
    assert not arbitrary_kind.is_valid
    assert arbitrary_kind.status == "INVALID"
    assert any(
        e["code"] == "UNSUPPORTED_RECORD_KIND"
        for e in arbitrary_kind.validation_errors
    )


def test_two_layer_deduplication_occurrence_and_fuzzy_matching() -> None:
    pid, aid, iid = uuid4(), uuid4(), uuid4()
    r1 = normalize_parsed_row(
        ParsedRawRow(
            row_number=2,
            source_type="groww_csv",
            raw_fields={
                "date": "2026-12-30",
                "execution_timestamp": "2026-12-30T10:00:00Z",
                "type": "Buy",
                "isin": "INE002A01018",
                "quantity": "1",
                "price": "100.00",
            },
        )
    )
    r2 = normalize_parsed_row(
        ParsedRawRow(
            row_number=3,
            source_type="groww_csv",
            raw_fields={
                "date": "2026-12-30",
                "execution_timestamp": "2026-12-30T09:00:00Z",
                "type": "Buy",
                "isin": "INE002A01018",
                "quantity": "1",
                "price": "100.00",
            },
        )
    )
    r3 = normalize_parsed_row(
        ParsedRawRow(
            row_number=4,
            source_type="groww_csv",
            raw_fields={
                "date": "2026-12-30",
                "type": "Buy",
                "isin": "INE002A01018",
                "quantity": "2",
                "price": "200.00",
                "external_ref_id": "EXT-1",
            },
        )
    )
    for r in (r1, r2, r3):
        r.instrument_id = iid

    econ_key = build_economic_tuple_key(
        portfolio_id=pid,
        account_id=aid,
        instrument_id=iid,
        txn_type="BUY",
        trade_date=date(2026, 12, 30),
        quantity=Decimal("1"),
        unit_price=Decimal("100.00"),
        net_amount=Decimal("100.00"),
        currency="INR",
    )
    fuzzy_cand = ExistingLedgerCandidate(
        txn_id=uuid4(),
        source_type="generic_csv",
        external_ref_id=None,
        instrument_id=iid,
        txn_type="BUY",
        trade_date=date(2026, 12, 31),
        currency="INR",
        net_amount=Decimal("400.00"),
    )

    classify_batch_duplicates(
        rows=[r1, r2, r3],
        portfolio_id=pid,
        account_id=aid,
        source_type="groww_csv",
        existing_ext_refs={},
        existing_economic_counts={econ_key: 1},
        fuzzy_candidates=[fuzzy_cand],
    )
    # r2 has earlier timestamp (09:00 < 10:00), so it gets occurrence_index=1 -> DUPLICATE_EXACT;
    # r1 gets occurrence_index=2 -> DUPLICATE_SUSPECTED.
    assert r2.status == "DUPLICATE_EXACT"
    assert r1.status == "DUPLICATE_SUSPECTED"
    assert r2.candidate_dedup_hash == compute_candidate_dedup_hash(
        portfolio_id=pid,
        account_id=aid,
        source_type="groww_csv",
        external_ref_id=None,
        instrument_id=iid,
        txn_type="BUY",
        trade_date=date(2026, 12, 30),
        quantity=Decimal("1"),
        unit_price=Decimal("100.00"),
        net_amount=Decimal("100.00"),
        currency="INR",
        occurrence_index=1,
    )
    # r3 matches fuzzy_cand from generic_csv -> DUPLICATE_SUSPECTED with suspected_match_txn_id
    assert r3.status == "DUPLICATE_SUSPECTED"
    assert r3.suspected_match_txn_id == str(fuzzy_cand.txn_id)
    assert datetime(2026, 12, 30, 9, 0, tzinfo=timezone.utc).isoformat() in r2.to_normalized_json()["execution_timestamp_utc"]


def test_partial_fills_sharing_external_ref_id_require_review() -> None:
    pid, aid, iid = uuid4(), uuid4(), uuid4()
    fill_1 = normalize_parsed_row(
        ParsedRawRow(
            row_number=2,
            source_type="groww_csv",
            raw_fields={
                "date": "2026-12-30",
                "type": "Buy",
                "isin": "INE002A01018",
                "quantity": "4",
                "price": "100.00",
                "external_ref_id": "ORD-SPLIT-99",
            },
        )
    )
    fill_2_conflict = normalize_parsed_row(
        ParsedRawRow(
            row_number=3,
            source_type="groww_csv",
            raw_fields={
                "date": "2026-12-30",
                "type": "Buy",
                "isin": "INE002A01018",
                "quantity": "6",
                "price": "100.00",
                "external_ref_id": "ORD-SPLIT-99",
            },
        )
    )
    fill_3_exact = normalize_parsed_row(
        ParsedRawRow(
            row_number=4,
            source_type="groww_csv",
            raw_fields={
                "date": "2026-12-30",
                "type": "Buy",
                "isin": "INE002A01018",
                "quantity": "4",
                "price": "100.00",
                "external_ref_id": "ORD-SPLIT-99",
            },
        )
    )
    for r in (fill_1, fill_2_conflict, fill_3_exact):
        r.instrument_id = iid

    classify_batch_duplicates(
        rows=[fill_1, fill_2_conflict, fill_3_exact],
        portfolio_id=pid,
        account_id=aid,
        source_type="groww_csv",
        existing_ext_refs={},
        existing_economic_counts={},
        fuzzy_candidates=[],
    )
    assert fill_1.status == "VALID"
    assert fill_2_conflict.status == "DUPLICATE_SUSPECTED"
    assert fill_3_exact.status == "DUPLICATE_EXACT"
