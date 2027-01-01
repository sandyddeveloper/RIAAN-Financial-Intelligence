"""Pure, plaintext-in-memory parsers for Stage 2 financial statement imports.

Supports:
- ``groww_csv`` / ``generic_csv`` (streaming UTF-8 / UTF-8-SIG CSV)
- ``groww_xlsx`` / ``generic_xlsx`` (OOXML ZIP/XML, two-pass formula-free, 1900/1904 dates)

CAS PDF source types (``cas_cams``, ``cas_kfintech``, ``cas_nsdl_cdsl``) are explicitly
marked as unsupported foundations until in-memory PDF extraction is implemented.
All parsing operates strictly on in-memory ``bytes`` without touching disk.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree as ET

from app.accounting.errors import InvalidFinancialValueError

_MAX_IMPORT_ROWS = 50_000
_CELL_REF_RE = re.compile(r"^([A-Z]+)(\d+)$")
_QUOTED_OR_BRACKET_RE = re.compile(r'"[^"]*"|\[[^\]]*\]')
_DATE_TOKEN_RE = re.compile(r"[ymdhMs]", re.IGNORECASE)
_BUILTIN_DATE_NUM_FMTS: frozenset[int] = frozenset(
    set(range(14, 23)) | set(range(27, 37)) | {45, 46, 47} | set(range(50, 59))
)
_UNSUPPORTED_CAS_SOURCES: frozenset[str] = frozenset(
    {"cas_cams", "cas_kfintech", "cas_nsdl_cdsl"}
)


@dataclass(frozen=True)
class ParsedRawRow:
    """Single raw row extracted from an uploaded financial statement."""

    row_number: int
    raw_fields: dict[str, str]
    source_type: str


def _col_letters_to_index(col: str) -> int:
    idx = 0
    for ch in col:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _parse_csv_bytes(*, source_type: str, data: bytes) -> list[ParsedRawRow]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise InvalidFinancialValueError("CSV payload must be valid UTF-8 text.") from exc

    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header_row = next(reader, None)
    except csv.Error as exc:
        raise InvalidFinancialValueError(f"Malformed CSV structure: {exc}") from exc

    if header_row is None:
        raise InvalidFinancialValueError("CSV payload contains no header row.")

    raw_headers = [h.strip() for h in header_row]
    if not any(raw_headers):
        raise InvalidFinancialValueError("CSV header row is empty.")

    parsed: list[ParsedRawRow] = []
    try:
        for idx, row in enumerate(reader, start=2):
            if not any(cell.strip() for cell in row):
                continue
            if len(parsed) >= _MAX_IMPORT_ROWS:
                raise InvalidFinancialValueError(
                    f"Import exceeds maximum allowed data rows ({_MAX_IMPORT_ROWS})."
                )
            fields: dict[str, str] = {}
            for col_idx, header in enumerate(raw_headers):
                if not header:
                    continue
                fields[header] = row[col_idx].strip() if col_idx < len(row) else ""
            parsed.append(
                ParsedRawRow(row_number=idx, raw_fields=fields, source_type=source_type)
            )
    except csv.Error as exc:
        raise InvalidFinancialValueError(f"Malformed CSV structure: {exc}") from exc

    if not parsed:
        raise InvalidFinancialValueError("CSV payload contains no data rows.")
    return parsed


def _read_xlsx_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    strings: list[str] = []
    for si in root:
        if si.tag.rsplit("}", 1)[-1] != "si":
            continue
        parts = [elem.text or "" for elem in si.iter() if elem.tag.rsplit("}", 1)[-1] == "t"]
        strings.append("".join(parts))
    return strings


def _is_1904_date_system(zf: zipfile.ZipFile) -> bool:
    if "xl/workbook.xml" not in zf.namelist():
        return False
    root = ET.fromstring(zf.read("xl/workbook.xml"))
    for elem in root.iter():
        if elem.tag.rsplit("}", 1)[-1] == "workbookPr":
            return elem.attrib.get("date1904", "0").strip().lower() in {"1", "true"}
    return False


def _is_custom_date_format(fmt_code: str) -> bool:
    cleaned = _QUOTED_OR_BRACKET_RE.sub("", fmt_code)
    return bool(_DATE_TOKEN_RE.search(cleaned))


def _read_xlsx_date_style_indices(zf: zipfile.ZipFile) -> set[int]:
    if "xl/styles.xml" not in zf.namelist():
        return set()
    root = ET.fromstring(zf.read("xl/styles.xml"))
    date_num_fmts = set(_BUILTIN_DATE_NUM_FMTS)
    for elem in root.iter():
        if elem.tag.rsplit("}", 1)[-1] == "numFmt":
            fmt_id_raw = elem.attrib.get("numFmtId")
            fmt_code = elem.attrib.get("formatCode", "")
            if fmt_id_raw is not None and _is_custom_date_format(fmt_code):
                try:
                    date_num_fmts.add(int(fmt_id_raw))
                except ValueError:
                    pass

    date_xf_indices: set[int] = set()
    for elem in root.iter():
        if elem.tag.rsplit("}", 1)[-1] == "cellXfs":
            xf_idx = 0
            for child in elem:
                if child.tag.rsplit("}", 1)[-1] != "xf":
                    continue
                fmt_id_raw = child.attrib.get("numFmtId")
                if fmt_id_raw is not None:
                    try:
                        if int(fmt_id_raw) in date_num_fmts:
                            date_xf_indices.add(xf_idx)
                    except ValueError:
                        pass
                xf_idx += 1
    return date_xf_indices


def _excel_serial_to_iso(serial_raw: str, *, is_1904: bool) -> str:
    try:
        serial = Decimal(serial_raw)
    except InvalidOperation as exc:
        raise InvalidFinancialValueError(
            f"Unsupported Excel date serial {serial_raw!r}."
        ) from exc
    if not serial.is_finite() or serial < 0 or serial > Decimal("2958465"):
        raise InvalidFinancialValueError(
            f"Excel date serial {serial_raw!r} is out of supported range."
        )
    days = int(serial)
    frac = serial - days
    if is_1904:
        base_date = date(1904, 1, 1) + timedelta(days=days)
    else:
        if days == 60:
            raise InvalidFinancialValueError("Invalid Excel 1900 leap-day serial 60.")
        if days < 60:
            base_date = date(1899, 12, 31) + timedelta(days=days)
        else:
            base_date = date(1899, 12, 30) + timedelta(days=days)

    if frac > 0:
        seconds = int((frac * Decimal("86400")).to_integral_value())
        dt = datetime(
            base_date.year, base_date.month, base_date.day, tzinfo=timezone.utc
        ) + timedelta(seconds=seconds)
        return dt.isoformat()
    return base_date.isoformat()


def _extract_xlsx_cell_value(
    cell: ET.Element,
    shared_strings: list[str],
    *,
    date_xf_indices: set[int],
    is_1904: bool,
) -> str:
    cell_type = cell.attrib.get("t", "")
    for child in cell:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "f":
            raise InvalidFinancialValueError(
                "XLSX contains dynamic formula cells (<f>), which are rejected."
            )

    if cell_type == "inlineStr":
        parts = [elem.text or "" for elem in cell.iter() if elem.tag.rsplit("}", 1)[-1] == "t"]
        val = "".join(parts).strip()
        if val.startswith("="):
            raise InvalidFinancialValueError("XLSX inline string formula rejected.")
        return val

    v_elem = next((c for c in cell if c.tag.rsplit("}", 1)[-1] == "v"), None)
    if v_elem is None or v_elem.text is None:
        return ""
    raw_val = v_elem.text.strip()
    if cell_type == "s":
        try:
            resolved = shared_strings[int(raw_val)].strip()
        except (ValueError, IndexError) as exc:
            raise InvalidFinancialValueError("Malformed XLSX shared string index.") from exc
        if resolved.startswith("="):
            raise InvalidFinancialValueError("XLSX shared string formula rejected.")
        return resolved
    if cell_type == "b":
        return "TRUE" if raw_val == "1" else "FALSE"
    if raw_val.startswith("="):
        raise InvalidFinancialValueError("XLSX cell formula rejected.")

    if cell_type in {"", "n"}:
        style_raw = cell.attrib.get("s")
        if style_raw is not None:
            try:
                if int(style_raw) in date_xf_indices:
                    return _excel_serial_to_iso(raw_val, is_1904=is_1904)
            except ValueError:
                pass
    return raw_val


def _parse_xlsx_bytes(*, source_type: str, data: bytes) -> list[ParsedRawRow]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data), mode="r")
    except zipfile.BadZipFile as exc:
        raise InvalidFinancialValueError("XLSX payload is not a valid ZIP archive.") from exc

    with zf:
        sheet_names = sorted(
            name
            for name in zf.namelist()
            if name.lower().startswith("xl/worksheets/sheet") and name.lower().endswith(".xml")
        )
        if not sheet_names:
            raise InvalidFinancialValueError("XLSX workbook contains no worksheets.")
        if len(sheet_names) > 1:
            raise InvalidFinancialValueError(
                "Multi-sheet XLSX workbooks are not supported; consolidate data into a single worksheet."
            )

        # Pass 1: strict formula check across all worksheets before reading values.
        for sheet_name in sheet_names:
            root = ET.fromstring(zf.read(sheet_name))
            for elem in root.iter():
                tag = elem.tag.rsplit("}", 1)[-1]
                if tag == "f":
                    raise InvalidFinancialValueError(
                        "XLSX contains dynamic formula cells (<f>), which are rejected."
                    )
                if tag in {"v", "t"} and elem.text and elem.text.lstrip().startswith("="):
                    raise InvalidFinancialValueError(
                        "XLSX contains formula-like cell value, which is rejected."
                    )

        # Pass 2: read static cell values & Excel 1900/1904 date styles from primary worksheet.
        shared_strings = _read_xlsx_shared_strings(zf)
        is_1904 = _is_1904_date_system(zf)
        date_xf_indices = _read_xlsx_date_style_indices(zf)
        sheet_root = ET.fromstring(zf.read(sheet_names[0]))
        extracted_rows: list[tuple[int, dict[int, str]]] = []
        max_col = 0

        for elem in sheet_root.iter():
            if elem.tag.rsplit("}", 1)[-1] != "row":
                continue
            row_cells: dict[int, str] = {}
            row_num = int(elem.attrib.get("r", len(extracted_rows) + 1))
            for cell in elem:
                if cell.tag.rsplit("}", 1)[-1] != "c":
                    continue
                ref = cell.attrib.get("r", "")
                match = _CELL_REF_RE.match(ref)
                col_idx = (
                    _col_letters_to_index(match.group(1))
                    if match is not None
                    else len(row_cells)
                )
                val = _extract_xlsx_cell_value(
                    cell,
                    shared_strings,
                    date_xf_indices=date_xf_indices,
                    is_1904=is_1904,
                )
                row_cells[col_idx] = val
                if col_idx > max_col:
                    max_col = col_idx
            if any(v.strip() for v in row_cells.values()):
                if len(extracted_rows) >= _MAX_IMPORT_ROWS + 1:
                    raise InvalidFinancialValueError(
                        f"Import exceeds maximum allowed data rows ({_MAX_IMPORT_ROWS})."
                    )
                extracted_rows.append((row_num, row_cells))

    if not extracted_rows:
        raise InvalidFinancialValueError("XLSX worksheet contains no data.")

    _, header_cells = extracted_rows[0]
    headers = {idx: header_cells.get(idx, "").strip() for idx in range(max_col + 1)}
    if not any(headers.values()):
        raise InvalidFinancialValueError("XLSX header row is empty.")

    parsed: list[ParsedRawRow] = []
    for row_num, cells in extracted_rows[1:]:
        if len(parsed) >= _MAX_IMPORT_ROWS:
            raise InvalidFinancialValueError(
                f"Import exceeds maximum allowed data rows ({_MAX_IMPORT_ROWS})."
            )
        fields = {
            headers[col_idx]: cells.get(col_idx, "").strip()
            for col_idx in range(max_col + 1)
            if headers.get(col_idx)
        }
        if any(fields.values()):
            parsed.append(
                ParsedRawRow(row_number=row_num, raw_fields=fields, source_type=source_type)
            )

    if not parsed:
        raise InvalidFinancialValueError("XLSX worksheet contains no data rows.")
    return parsed


def parse_import_bytes(
    *, source_type: str, data: bytes, pdf_password: str | None = None
) -> list[ParsedRawRow]:
    """Parse uploaded statement bytes into raw rows deterministically in memory."""
    if not data:
        raise InvalidFinancialValueError("Import payload is empty.")
    if source_type in {"groww_csv", "generic_csv"}:
        if pdf_password is not None:
            raise InvalidFinancialValueError(
                "X-PDF-Password header is only supported for CAS PDF imports."
            )
        return _parse_csv_bytes(source_type=source_type, data=data)
    if source_type in {"groww_xlsx", "generic_xlsx"}:
        if pdf_password is not None:
            raise InvalidFinancialValueError(
                "X-PDF-Password header is only supported for CAS PDF imports."
            )
        return _parse_xlsx_bytes(source_type=source_type, data=data)
    if source_type in _UNSUPPORTED_CAS_SOURCES:
        from app.accounting.services.cas_parser import parse_cas_pages
        from app.accounting.services.pdf_worker import extract_pdf_pages_isolated

        pages = extract_pdf_pages_isolated(data=data, password=pdf_password)
        return parse_cas_pages(source_type=source_type, pages=pages).rows
    raise InvalidFinancialValueError(f"No Stage 2 parser available for source_type {source_type!r}.")
