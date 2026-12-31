"""Unit tests for Stage 1 EncryptedFileVault, import security guards, and log redaction."""

from __future__ import annotations

import io
import os
import time
import zipfile
from pathlib import Path
from uuid import uuid4

import pytest
from app.accounting.errors import InvalidFinancialValueError
from app.accounting.services.import_guards import sanitize_filename, validate_import_payload
from app.accounting.services.vault import EncryptedFileVault
from app.core.crypto import SecretCipher
from app.core.logging import redact_data, redact_text
from cryptography.fernet import Fernet

pytestmark = pytest.mark.unit


def _build_minimal_xlsx(*, with_formula: bool = False, with_macro: bool = False, with_xxe: bool = False) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            "</Types>",
        )
        cell_xml = (
            '<c r="A1"><f>1+1</f><v>2</v></c>'
            if with_formula
            else '<c r="A1" t="inlineStr"><is><t>INFY</t></is></c>'
        )
        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<sheetData><row r=\"1\">{cell_xml}</row></sheetData>"
            "</worksheet>"
        )
        if with_xxe:
            sheet_xml = '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>' + sheet_xml
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
        if with_macro:
            zf.writestr("xl/vbaProject.bin", b"FAKEVBA")
    return buf.getvalue()


def test_encrypted_vault_atomic_roundtrip_and_orphan_cleanup(tmp_path: Path) -> None:
    cipher = SecretCipher(Fernet.generate_key().decode("utf-8"))
    vault = EncryptedFileVault(tmp_path / "vault")
    uid = uuid4()
    plaintext = b"date,symbol,qty\n2026-12-30,INFY,10\n"

    rel_path, token = vault.write_encrypted(user_id=uid, plaintext_bytes=plaintext, cipher=cipher)
    disk_file = vault.root / rel_path
    assert disk_file.exists()
    # Disk file must never contain plaintext.
    assert b"INFY" not in disk_file.read_bytes()
    assert vault.read_decrypted(encrypted_path_token=token, cipher=cipher) == plaintext

    # Fresh .enc.tmp is preserved (active upload safety), stale .enc.tmp and orphan .enc are removed.
    orphan_enc = vault.root / str(uid) / "orphan.enc"
    fresh_tmp = vault.root / str(uid) / "active.enc.tmp"
    stale_tmp = vault.root / str(uid) / "crashed.enc.tmp"
    orphan_enc.write_bytes(b"junk")
    fresh_tmp.write_bytes(b"active")
    stale_tmp.write_bytes(b"tmp")
    old_ts = time.time() - 600
    os.utime(stale_tmp, (old_ts, old_ts))

    removed = vault.cleanup_orphans(user_id=uid, referenced_rel_paths={rel_path})
    assert removed == 2
    assert disk_file.exists()
    assert fresh_tmp.exists()
    assert not orphan_enc.exists()
    assert not stale_tmp.exists()

    with pytest.raises(ValueError, match="escapes"):
        vault.delete_relative_path("../outside.enc")


def test_import_guards_filename_mime_magic_macro_and_formula_checks() -> None:
    assert sanitize_filename("../../evil/stmt.csv") == "stmt.csv"
    assert sanitize_filename(r"C:\Users\me\groww.xlsx") == "groww.xlsx"
    with pytest.raises(InvalidFinancialValueError):
        sanitize_filename("macro.xlsm")
    with pytest.raises(InvalidFinancialValueError):
        sanitize_filename("..")

    # Disguised executable & HTML rejected
    with pytest.raises(InvalidFinancialValueError):
        validate_import_payload(
            source_type="generic_csv",
            original_filename="fake.csv",
            mime_type="text/csv",
            data=b"MZ\x90\x00fakeexe",
        )
    with pytest.raises(InvalidFinancialValueError):
        validate_import_payload(
            source_type="generic_csv",
            original_filename="fake.csv",
            mime_type="text/csv",
            data=b"<html><script>alert(1)</script></html>",
        )

    # CSV formula injection rejected (including leading whitespace/tabs/CR); signed numeric cells allowed
    for bad_csv_bytes in (
        b"symbol,note\nINFY,=CMD('calc')\n",
        b"symbol,note\nINFY,  =CMD('calc')\n",
        b"symbol,note\nINFY,\t=1+1\n",
        b"symbol,note\nINFY,\r@SUM(1,2)\n",
        b"symbol,note\nINFY,  +cmd|'/C calc'!A0\n",
        b"symbol,note\nINFY,  -cmd\n",
    ):
        with pytest.raises(InvalidFinancialValueError):
            validate_import_payload(
                source_type="groww_csv",
                original_filename="bad.csv",
                mime_type="text/csv",
                data=bad_csv_bytes,
            )
    name, mime = validate_import_payload(
        source_type="groww_csv",
        original_filename="ok.csv",
        mime_type="text/csv",
        data=b"symbol,pnl\nINFY, -1500.50 \nTCS, +250.00 \n",
    )
    assert name == "ok.csv"
    assert mime == "text/csv"

    # XLSX formula, macro, and XXE rejected; clean XLSX accepted
    with pytest.raises(InvalidFinancialValueError, match="formula"):
        validate_import_payload(
            source_type="groww_xlsx",
            original_filename="f.xlsx",
            mime_type="application/octet-stream",
            data=_build_minimal_xlsx(with_formula=True),
        )
    with pytest.raises(InvalidFinancialValueError, match="vbaProject"):
        validate_import_payload(
            source_type="groww_xlsx",
            original_filename="m.xlsx",
            mime_type="application/octet-stream",
            data=_build_minimal_xlsx(with_macro=True),
        )
    with pytest.raises(InvalidFinancialValueError, match="DTD/ENTITY"):
        validate_import_payload(
            source_type="groww_xlsx",
            original_filename="x.xlsx",
            mime_type="application/octet-stream",
            data=_build_minimal_xlsx(with_xxe=True),
        )
    validate_import_payload(
        source_type="groww_xlsx",
        original_filename="ok.xlsx",
        mime_type="application/octet-stream",
        data=_build_minimal_xlsx(),
    )

    # PDF magic
    validate_import_payload(
        source_type="cas_cams",
        original_filename="cas.pdf",
        mime_type="application/pdf",
        data=b"%PDF-1.7\n...",
    )


def test_x_pdf_password_redacted_in_logs() -> None:
    assert "SecretPdf99" not in redact_text("X-PDF-Password: SecretPdf99")
    red = redact_data({"headers": {"X-PDF-Password": "SecretPdf99"}})
    assert red["headers"]["X-PDF-Password"] == "[REDACTED]"
