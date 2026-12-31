"""Pure, plaintext-in-memory parsers for Stage 2 financial statement imports.

Supports:
- ``groww_csv`` / ``generic_csv`` (UTF-8 / UTF-8-SIG CSV)
- ``groww_xlsx`` / ``generic_xlsx`` (OOXML ZIP/XML, two-pass formula-free)
- ``cas_cams`` / ``cas_kfintech`` / ``cas_nsdl_cdsl`` (CAS foundation text/stream parser)

All parsing operates strictly on in-memory ``bytes`` without touching disk.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from dataclasses import dataclass
from xml.etree import ElementTree as ET

from app.accounting.errors import InvalidFinancialValueError

_MAX_IMPORT_ROWS = 50_000
_CELL_REF_RE = re.compile(r"^([A-Z]+)(\d+)$")
_CAS_KV_RE = re.compile(r"([A-Za-z0-9_]+)\s*=\s*([^|]+)")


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
        rows = list(reader)
    except csv.Error as exc:
        raise InvalidFinancialValueError(f"Malformed CSV structure: {exc}") from exc

    if not rows:
        raise InvalidFinancialValueError("CSV payload contains no header row.")

    raw_headers = [h.strip() for h in rows[0]]
    if not any(raw_headers):
        raise InvalidFinancialValueError("CSV header row is empty.")

    parsed: list[ParsedRawRow] = []
    for idx, row in enumerate(rows[1:], start=2):
        if len(parsed) >= _MAX_IMPORT_ROWS:
            raise InvalidFinancialValueError(
                f"Import exceeds maximum allowed data rows ({_MAX_IMPORT_ROWS})."
            )
        if not any(cell.strip() for cell in row):
            continue
        fields: dict[str, str] = {}
        for col_idx, header in enumerate(raw_headers):
            if not header:
                continue
            fields[header] = row[col_idx].strip() if col_idx < len(row) else ""
        parsed.append(ParsedRawRow(row_number=idx, raw_fields=fields, source_type=source_type))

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


def _extract_xlsx_cell_value(cell: ET.Element, shared_strings: list[str]) -> str:
    cell_type = cell.attrib.get("t", "")
    # Pass 1 already rejects <f>, but guard defensively here as well.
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

        # Pass 2: read static cell values from the primary worksheet.
        shared_strings = _read_xlsx_shared_strings(zf)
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
                val = _extract_xlsx_cell_value(cell, shared_strings)
                row_cells[col_idx] = val
                if col_idx > max_col:
                    max_col = col_idx
            if any(v.strip() for v in row_cells.values()):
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


def _parse_cas_foundation_bytes(*, source_type: str, data: bytes) -> list[ParsedRawRow]:
    """Foundation parser for CAS statements (CAMS / KFintech / NSDL-CDSL).

    Extracts structured ``key=value | ...`` lines from normalized CAS text/PDF
    streams without writing any plaintext to disk.
    """
    text = data.decode("latin-1")
    parsed: list[ParsedRawRow] = []
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("%") or "CAS_ROW|" not in line:
            continue
        payload = line.split("CAS_ROW|", 1)[1]
        fields: dict[str, str] = {}
        for key, val in _CAS_KV_RE.findall(payload):
            fields[key.strip()] = val.strip()
        if fields:
            if len(parsed) >= _MAX_IMPORT_ROWS:
                raise InvalidFinancialValueError(
                    f"CAS import exceeds maximum allowed data rows ({_MAX_IMPORT_ROWS})."
                )
            parsed.append(
                ParsedRawRow(row_number=line_no, raw_fields=fields, source_type=source_type)
            )

    if not parsed:
        raise InvalidFinancialValueError(
            f"No parseable CAS records found in {source_type} payload."
        )
    return parsed


def parse_import_bytes(*, source_type: str, data: bytes) -> list[ParsedRawRow]:
    """Parse uploaded statement bytes into raw rows deterministically in memory."""
    if not data:
        raise InvalidFinancialValueError("Import payload is empty.")
    if source_type in {"groww_csv", "generic_csv"}:
        return _parse_csv_bytes(source_type=source_type, data=data)
    if source_type in {"groww_xlsx", "generic_xlsx"}:
        return _parse_xlsx_bytes(source_type=source_type, data=data)
    if source_type in {"cas_cams", "cas_kfintech", "cas_nsdl_cdsl"}:
        return _parse_cas_foundation_bytes(source_type=source_type, data=data)
    raise InvalidFinancialValueError(f"No Stage 2 parser available for source_type {source_type!r}.")
