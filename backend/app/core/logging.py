"""Structured logging with mandatory secret and Indian PII redaction."""

from __future__ import annotations

import json
import logging
import re
import sys
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any

REDACTED = "[REDACTED]"
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(password|passwd|pwd|secret|token|authorization|cookie|api[_-]?key|"
    r"private[_-]?key|access[_-]?key|refresh|pan|aadhaar|aadhar|boid|demat|"
    r"folio|bank[_-]?account|ifsc|upi|credit[_-]?card|card[_-]?number|encryption[_-]?key)"
)

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Bearer / JWT tokens
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9\-._~+/]+=*"), r"\1 " + REDACTED),
    (re.compile(r"\beyJ[A-Za-z0-9\-_]+\.eyJ[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\b"), REDACTED),
    # Connection strings containing passwords (scheme://user:password@host)
    (re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*://[^:/@\s]+:)([^@\s]+)(@)"), r"\1" + REDACTED + r"\3"),
    # Inline key=value / key: value secrets (including X-PDF-Password header)
    (
        re.compile(
            r"(?i)(x-pdf-password|password|passwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|jwt[_-]?secret)"
            r"([\"']?\s*[:=]\s*[\"']?)([^\s\"',;}]+)"
        ),
        r"\1\2" + REDACTED,
    ),
    # Indian PAN (e.g., ABCDE1234F)
    (re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b"), "[REDACTED_PAN]"),
    # Indian Aadhaar (12 digits, optional spaces/hyphens, starting 2-9)
    (re.compile(r"\b[2-9][0-9]{3}[\s\-]?[0-9]{4}[\s\-]?[0-9]{4}\b"), "[REDACTED_AADHAAR]"),
    # NSDL Demat ID (IN + 14 digits) & CDSL BOID (16 digits)
    (re.compile(r"\bIN[0-9]{14}\b"), "[REDACTED_BOID]"),
    # Indian IFSC (4 letters + '0' + 6 alphanumerics)
    (re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b"), "[REDACTED_IFSC]"),
    # Contextual Folio numbers (e.g., "Folio No: 91029384/12" or JSON '"folio": "91029384/12"')
    (
        re.compile(
            r"(?i)\b(folio(?:\s*(?:no|num|number|#))?[\"']?\s*[:=#-]?\s*[\"']?)([A-Z0-9][A-Z0-9/\-]{3,23})"
        ),
        r"\1[REDACTED_FOLIO]",
    ),
    # Contextual Bank Account numbers (e.g., "Account No: 1234-5678-9012" or JSON '"account": "1234567890"')
    (
        re.compile(
            r"(?i)\b((?:bank\s+)?(?:a/c|acct|account)(?:\s*(?:no|num|number|#))?[\"']?\s*[:=#-]?\s*[\"']?)([0-9][0-9\s\-]{7,19}[0-9])"
        ),
        r"\1[REDACTED_ACCOUNT]",
    ),
    # Indian UPI handles (known PSP suffixes or explicit "UPI:" / JSON '"upi":' prefix)
    (
        re.compile(
            r"(?i)\b[a-z0-9._-]{2,}@(?:okicici|okaxis|okhdfcbank|oksbi|ybl|ibl|axl|paytm|upi|icici|hdfcbank|sbi|apl)\b"
        ),
        "[REDACTED_UPI]",
    ),
    (
        re.compile(r"(?i)\b(upi(?:\s*id)?[\"']?\s*[:=#-]?\s*[\"']?)([a-z0-9._-]+@[a-z0-9.-]+)"),
        r"\1[REDACTED_UPI]",
    ),
    # Common LLM / cloud API key prefixes
    (re.compile(r"\b(?:AIza[0-9A-Za-z\-_]{20,}|sk-ant-[0-9A-Za-z\-_]{16,}|sk-[0-9A-Za-z\-_]{20,})\b"), REDACTED),
    # Payment card numbers (13-19 digits, grouped or continuous)
    (re.compile(r"(?<!\d)(?:\d[ -]?){13,18}\d(?!\d)"), "[REDACTED_CARD]"),
)


def redact_text(value: str) -> str:
    """Scrub secrets, tokens, connection credentials, and Indian PII from free text."""
    if _UUID_RE.fullmatch(value):
        return value
    result = value
    for pattern, replacement in _PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact_data(value: Any) -> Any:
    """Recursively redact sensitive keys and string values inside nested structures."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        sanitized: dict[Any, Any] = {}
        for k, v in value.items():
            if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k):
                sanitized[k] = REDACTED
            else:
                sanitized[k] = redact_data(v)
        return sanitized
    if isinstance(value, list):
        return [redact_data(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_data(item) for item in value)
    return value


class RedactingJsonFormatter(logging.Formatter):
    """Emit compact single-line JSON logs with automatic secret/PII scrubbing."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact_text(record.getMessage()),
        }
        req_id = request_id_var.get()
        if req_id:
            payload["request_id"] = req_id
        extra_fields = getattr(record, "extra_fields", None)
        if isinstance(extra_fields, dict):
            payload["fields"] = redact_data(extra_fields)
        if record.exc_info:
            payload["exc"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(payload, default=str, ensure_ascii=False)


class RedactingTextFormatter(logging.Formatter):
    """Human-readable local formatter with redaction enabled."""

    def format(self, record: logging.LogRecord) -> str:
        req_id = request_id_var.get() or "-"
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        msg = redact_text(record.getMessage())
        line = f"{ts} {record.levelname:<7} [{req_id}] {record.name}: {msg}"
        if record.exc_info:
            line += "\n" + redact_text(self.formatException(record.exc_info))
        return line


def configure_logging(*, level: str = "INFO", json_logs: bool = True) -> None:
    """Configure root logger idempotently for structured redacted output."""
    root = logging.getLogger()
    root.setLevel(level.upper())
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(RedactingJsonFormatter() if json_logs else RedactingTextFormatter())
    root.handlers.clear()
    root.addHandler(handler)
    # Quiet chatty third-party loggers.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
