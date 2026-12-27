"""Unit tests for log and metadata secret/Indian-PII redaction."""

from __future__ import annotations

import json
import logging

import pytest
from app.core.logging import REDACTED, RedactingJsonFormatter, redact_data, redact_text

pytestmark = pytest.mark.unit


def test_redact_text_scrubs_secrets_and_indian_pii() -> None:
    sample = (
        "Authorization: Bearer abc.def.ghi "
        "db=postgresql+asyncpg://riaan:SuperSecret@127.0.0.1:5432/db "
        "password=MyPassword123 "
        "PAN=ABCDE1234F "
        "Aadhaar=2345 6789 0123 "
        "NSDL=IN30021412345678 "
        "jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature123"
    )
    cleaned = redact_text(sample)
    assert "SuperSecret" not in cleaned
    assert "MyPassword123" not in cleaned
    assert "ABCDE1234F" not in cleaned
    assert "2345 6789 0123" not in cleaned
    assert "IN30021412345678" not in cleaned
    assert "signature123" not in cleaned
    assert REDACTED in cleaned
    assert "[REDACTED_PAN]" in cleaned
    assert "[REDACTED_AADHAAR]" in cleaned
    assert "[REDACTED_BOID]" in cleaned


def test_redact_data_nested_keys() -> None:
    payload = {
        "user": "alice",
        "password": "plain-password",
        "nested": {"api_key": "sk-123456", "folio_number": "12345/67", "safe": "hello"},
        "items": [{"token": "xyz"}],
    }
    cleaned = redact_data(payload)
    assert cleaned["user"] == "alice"
    assert cleaned["password"] == REDACTED
    assert cleaned["nested"]["api_key"] == REDACTED
    assert cleaned["nested"]["folio_number"] == REDACTED
    assert cleaned["nested"]["safe"] == "hello"
    assert cleaned["items"][0]["token"] == REDACTED


def test_json_formatter_redacts_message_and_extra() -> None:
    formatter = RedactingJsonFormatter()
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="login failed for PAN=ABCDE1234F password=secretpw",
        args=(),
        exc_info=None,
    )
    record.extra_fields = {"api_key": "topsecret"}
    parsed = json.loads(formatter.format(record))
    assert "ABCDE1234F" not in parsed["msg"]
    assert "secretpw" not in parsed["msg"]
    assert parsed["fields"]["api_key"] == REDACTED
