"""Input hardening, MIME/magic-byte, filename, macro, and formula guards for staged imports."""

from __future__ import annotations

import csv
import io
import zipfile
from xml.etree import ElementTree as ET

from app.accounting.errors import InvalidFinancialValueError

VALID_SOURCE_TYPES: frozenset[str] = frozenset(
    {
        "groww_csv",
        "groww_xlsx",
        "groww_pdf",
        "cas_cams",
        "cas_kfintech",
        "cas_nsdl_cdsl",
        "generic_csv",
        "generic_xlsx",
        "broker_sync",
        "manual_nav",
    }
)

_CSV_SOURCES = frozenset({"groww_csv", "generic_csv"})
_XLSX_SOURCES = frozenset({"groww_xlsx", "generic_xlsx"})
_PDF_SOURCES = frozenset({"groww_pdf", "cas_cams", "cas_kfintech", "cas_nsdl_cdsl"})

_CSV_MIMES = frozenset(
    {"text/csv", "application/csv", "text/plain", "application/octet-stream"}
)
_XLSX_MIMES = frozenset(
    {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/octet-stream",
    }
)
_PDF_MIMES = frozenset({"application/pdf", "application/octet-stream"})

_MAX_IMPORT_ROWS = 50_000
_MAX_ZIP_ENTRIES = 2_000
_MAX_ZIP_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MiB ZIP-bomb ceiling

_EXECUTABLE_SIGNATURES: tuple[bytes, ...] = (
    b"MZ",        # Windows PE/EXE/DLL
    b"\x7fELF",   # Linux ELF
    b"#!",        # Shell script
    b"<?php",     # PHP script
)


def sanitize_filename(raw_name: str | None) -> str:
    """Strip directory components and reject dangerous or empty filenames."""
    if raw_name is None:
        raise InvalidFinancialValueError("original_filename is required.")
    if "\x00" in raw_name:
        raise InvalidFinancialValueError("original_filename contains invalid NUL byte.")
    base = raw_name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not base or base in {".", ".."}:
        raise InvalidFinancialValueError("original_filename is invalid.")
    if base.lower().endswith(".xlsm"):
        raise InvalidFinancialValueError("Macro-enabled .xlsm workbooks are rejected.")
    return base[:255]


def _reject_disguised_executable_or_html(data: bytes) -> None:
    head = data[:512].lstrip()
    for sig in _EXECUTABLE_SIGNATURES:
        if head.startswith(sig):
            raise InvalidFinancialValueError(
                "Uploaded payload matches executable/script signature and was rejected."
            )
    head_lower = head.lower()
    if head_lower.startswith((b"<!doctype html", b"<html", b"<script")):
        raise InvalidFinancialValueError(
            "Uploaded payload appears to be HTML/script rather than a financial statement."
        )


def _is_signed_numeric_cell(value: str) -> bool:
    stripped = value.strip()
    if len(stripped) < 2 or stripped[0] not in {"+", "-"}:
        return False
    rest = stripped[1:].replace(",", "").replace(".", "", 1)
    return rest.isdigit()


def _validate_csv_payload(data: bytes) -> None:
    if b"\x00" in data:
        raise InvalidFinancialValueError("CSV payload contains binary NUL bytes.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise InvalidFinancialValueError("CSV payload must be valid UTF-8 text.") from exc

    reader = csv.reader(io.StringIO(text, newline=""))
    row_count = 0
    try:
        for row in reader:
            row_count += 1
            if row_count > _MAX_IMPORT_ROWS:
                raise InvalidFinancialValueError(
                    f"CSV exceeds maximum allowed rows ({_MAX_IMPORT_ROWS})."
                )
            for cell in row:
                if not cell:
                    continue
                if cell[0] in {"\t", "\r"}:
                    raise InvalidFinancialValueError(
                        "CSV contains potential formula-injection control prefix and was rejected."
                    )
                stripped = cell.lstrip(" \t\r\n\x0b\x0c")
                if not stripped:
                    continue
                first = stripped[0]
                if first in {"=", "@"} or (
                    first in {"+", "-"} and not _is_signed_numeric_cell(stripped)
                ):
                    raise InvalidFinancialValueError(
                        "CSV contains potential formula-injection prefix and was rejected."
                    )
    except csv.Error as exc:
        raise InvalidFinancialValueError(f"Malformed CSV structure: {exc}") from exc


def _validate_xlsx_payload(data: bytes) -> None:
    if not data.startswith(b"PK\x03\x04"):
        raise InvalidFinancialValueError("XLSX payload must have a valid ZIP/OOXML signature.")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data), mode="r")
    except zipfile.BadZipFile as exc:
        raise InvalidFinancialValueError("XLSX payload is not a valid ZIP archive.") from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > _MAX_ZIP_ENTRIES:
            raise InvalidFinancialValueError("XLSX archive exceeds maximum entry count.")
        total_uncompressed = sum(info.file_size for info in infos)
        if total_uncompressed > _MAX_ZIP_UNCOMPRESSED_BYTES:
            raise InvalidFinancialValueError(
                "XLSX archive exceeds maximum uncompressed size (ZIP bomb rejected)."
            )

        for info in infos:
            lower_name = info.filename.lower()
            if "vbaproject.bin" in lower_name or lower_name.endswith(".bin"):
                raise InvalidFinancialValueError(
                    "Macro-enabled workbook content (vbaProject.bin) is rejected."
                )
            if lower_name.endswith(".xml") or lower_name.endswith(".rels"):
                raw_xml = zf.read(info.filename)
                upper_xml = raw_xml[:2048].upper()
                if b"<!DOCTYPE" in upper_xml or b"<!ENTITY" in upper_xml:
                    raise InvalidFinancialValueError(
                        "XLSX XML contains forbidden DTD/ENTITY declaration."
                    )
                if lower_name == "[content_types].xml" and b"macroenabled" in raw_xml.lower():
                    raise InvalidFinancialValueError(
                        "Macro-enabled OOXML content type is rejected."
                    )
                if lower_name.startswith("xl/worksheets/sheet") and lower_name.endswith(".xml"):
                    try:
                        root = ET.fromstring(raw_xml)
                    except ET.ParseError as exc:
                        raise InvalidFinancialValueError("Malformed worksheet XML in XLSX.") from exc
                    row_count = 0
                    for elem in root.iter():
                        tag = elem.tag.rsplit("}", 1)[-1]
                        if tag == "row":
                            row_count += 1
                            if row_count > _MAX_IMPORT_ROWS:
                                raise InvalidFinancialValueError(
                                    f"XLSX worksheet exceeds maximum rows ({_MAX_IMPORT_ROWS})."
                                )
                        elif tag == "f":
                            raise InvalidFinancialValueError(
                                "XLSX contains dynamic formula cells (<f>), which are rejected."
                            )


def _validate_pdf_payload(data: bytes) -> None:
    if not data.startswith(b"%PDF-"):
        raise InvalidFinancialValueError("PDF payload must start with %PDF- signature.")


def validate_import_payload(
    *,
    source_type: str,
    original_filename: str | None,
    mime_type: str | None,
    data: bytes,
) -> tuple[str, str]:
    """Validate source_type, filename, MIME, magic bytes, macro/formula safety.

    Returns ``(sanitized_filename, normalized_mime_type)``.
    """
    if source_type not in VALID_SOURCE_TYPES:
        raise InvalidFinancialValueError(f"Unsupported source_type {source_type!r}.")
    clean_name = sanitize_filename(original_filename)
    if not data:
        raise InvalidFinancialValueError("Uploaded import payload must not be empty.")

    _reject_disguised_executable_or_html(data)
    norm_mime = (mime_type or "application/octet-stream").split(";", 1)[0].strip().lower()

    if source_type in _CSV_SOURCES:
        if norm_mime not in _CSV_MIMES:
            raise InvalidFinancialValueError(f"Unsupported MIME type {norm_mime!r} for CSV.")
        _validate_csv_payload(data)
        return clean_name, norm_mime

    if source_type in _XLSX_SOURCES:
        if norm_mime not in _XLSX_MIMES:
            raise InvalidFinancialValueError(f"Unsupported MIME type {norm_mime!r} for XLSX.")
        _validate_xlsx_payload(data)
        return clean_name, norm_mime

    if source_type in _PDF_SOURCES:
        if norm_mime not in _PDF_MIMES:
            raise InvalidFinancialValueError(f"Unsupported MIME type {norm_mime!r} for PDF.")
        _validate_pdf_payload(data)
        return clean_name, norm_mime

    return clean_name, norm_mime
