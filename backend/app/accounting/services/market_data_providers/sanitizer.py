"""Centralized sanitization for persisted provider error summaries and API responses (Phase A2.4)."""

from __future__ import annotations

import re

from app.core.logging import redact_text

_RAW_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_AUTH_SCHEME_RE = re.compile(r"\b(Bearer|Basic|Token)\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    r"\b(api[_-]?key|apikey|token|access[_-]?token|secret|password|authorization|x-api-key)\s*[:=]\s*[^\s,;\"']+",
    re.IGNORECASE,
)


def sanitize_provider_error_summary(raw: str | BaseException | None, *, max_len: int = 500) -> str | None:
    """Sanitize provider/sync errors before database persistence or API serialization.

    Strips raw URLs, auth schemes, and key-value secrets so sensitive credentials or
    upstream endpoints never enter ``error_summary`` or HTTP error payloads.
    """
    if raw is None:
        return None
    text = f"{type(raw).__name__}: {raw}" if isinstance(raw, BaseException) else str(raw)
    cleaned = redact_text(text)
    cleaned = _RAW_URL_RE.sub("[URL_REDACTED]", cleaned)
    cleaned = _AUTH_SCHEME_RE.sub(r"\1 [REDACTED]", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1=[REDACTED]", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3] + "..."
    return cleaned or "Provider error"
