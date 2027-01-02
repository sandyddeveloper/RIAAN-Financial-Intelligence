"""Dual-gate cloud egress controller and fail-closed final-payload PII scrubber (Stage B2)."""

from __future__ import annotations

import json
import math
import re
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai_core.errors import CloudEgressBlockedError, PiiEgressViolationError
from app.ai_core.llm.base import MAX_PROMPT_CHARS
from app.config.settings import Settings
from app.core.logging import redact_text
from app.db.models.ai_core import LlmProviderConfig

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(password|passwd|pwd|secret|token|authorization|cookie|api[_-]?key|"
    r"private[_-]?key|access[_-]?key|refresh|pan|aadhaar|aadhar|boid|demat|"
    r"folio|bank[_-]?account|ifsc|upi|credit[_-]?card|card[_-]?number|encryption[_-]?key)"
)

# Residual high-confidence PII/secret checks run on the final serialized JSON payload.
_RESIDUAL_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PAN", re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")),
    ("AADHAAR", re.compile(r"\b[2-9][0-9]{3}[\s\-]?[0-9]{4}[\s\-]?[0-9]{4}\b")),
    ("BOID", re.compile(r"\bIN[0-9]{14}\b")),
    ("IFSC", re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9\-_]+\.eyJ[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\b")),
    ("API_KEY", re.compile(r"\b(?:AIza[0-9A-Za-z\-_]{20,}|sk-ant-[0-9A-Za-z\-_]{16,}|sk-[0-9A-Za-z\-_]{20,})\b")),
    ("BEARER", re.compile(r"(?i)\bbearer\s+(?!\[REDACTED\])[A-Za-z0-9\-._~+/]+=*")),
)


def _scrub_json_value(value: Any, *, depth: int = 0) -> Any:
    """Strictly validate JSON types and recursively scrub all strings and sensitive keys."""
    if depth > 32:
        raise PiiEgressViolationError("Outbound payload exceeds maximum nesting depth.")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise PiiEgressViolationError("Non-finite float is forbidden in outbound LLM payload.")
        return value
    if isinstance(value, str):
        if "\x00" in value:
            raise PiiEgressViolationError("NUL byte is forbidden in outbound LLM payload.")
        try:
            value.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            raise PiiEgressViolationError("Invalid UTF-8 string in outbound LLM payload.") from exc
        return redact_text(value)
    if isinstance(value, list):
        return [_scrub_json_value(item, depth=depth + 1) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise PiiEgressViolationError("Outbound payload dict keys must be strings.")
            if _SENSITIVE_KEY_RE.search(k):
                out[k] = "[REDACTED]"
            else:
                out[k] = _scrub_json_value(v, depth=depth + 1)
        return out
    raise PiiEgressViolationError(
        f"Unsupported type {type(value).__name__!r} in outbound LLM payload."
    )


def verify_no_residual_pii(serialized_json: str) -> None:
    """Fail closed if any high-confidence PII or secret pattern survived scrubbing."""
    for label, pattern in _RESIDUAL_FORBIDDEN_PATTERNS:
        if pattern.search(serialized_json):
            raise PiiEgressViolationError(
                f"Residual {label} pattern detected after scrubbing; cloud egress aborted."
            )


def scrub_outbound_payload(payload: dict[str, Any], *, max_chars: int = MAX_PROMPT_CHARS) -> bytes:
    """Scrub, serialize, size-check, and residual-verify a complete provider JSON payload."""
    if not isinstance(payload, dict):
        raise PiiEgressViolationError("Outbound provider payload must be a JSON object.")
    try:
        scrubbed = _scrub_json_value(payload)
        serialized = json.dumps(scrubbed, ensure_ascii=False, separators=(",", ":"))
    except PiiEgressViolationError:
        raise
    except Exception as exc:
        raise PiiEgressViolationError(
            f"Outbound PII scrubber failed closed: {type(exc).__name__}"
        ) from exc

    if len(serialized) > max_chars:
        raise PiiEgressViolationError(
            f"Outbound LLM payload exceeds maximum size ({len(serialized)} > {max_chars} chars)."
        )
    verify_no_residual_pii(serialized)
    return serialized.encode("utf-8")


class CloudEgressGate:
    """Enforces dual opt-in (global + owner-verified config) and final-payload PII scrubbing."""

    def __init__(self, db: AsyncSession, *, settings: Settings) -> None:
        self._db = db
        self._settings = settings

    async def resolve_authorized_config(
        self,
        *,
        user_id: UUID,
        provider_code: str,
        config_id: UUID | None = None,
        config_name: str = "default",
    ) -> LlmProviderConfig:
        """Verify global + owner-scoped per-user cloud egress opt-in and return the config."""
        if not self._settings.cloud_llm_egress_enabled:
            raise CloudEgressBlockedError(
                "Cloud LLM egress is disabled by global configuration (cloud_llm_egress_enabled=False)."
            )

        stmt = select(LlmProviderConfig).where(
            LlmProviderConfig.user_id == user_id,
            LlmProviderConfig.provider_code == provider_code,
        )
        if config_id is not None:
            stmt = stmt.where(LlmProviderConfig.id == config_id)
        else:
            stmt = stmt.where(LlmProviderConfig.config_name == config_name)

        cfg = (await self._db.execute(stmt)).scalar_one_or_none()
        if cfg is None or cfg.user_id != user_id:
            raise CloudEgressBlockedError(
                f"No owned cloud LLM configuration found for provider {provider_code!r}."
            )
        if cfg.is_local:
            raise CloudEgressBlockedError("Local Ollama config cannot be used for cloud egress.")
        if not cfg.is_active:
            raise CloudEgressBlockedError(
                f"Cloud LLM configuration {cfg.config_name!r} is inactive."
            )
        if not cfg.cloud_egress_allowed:
            raise CloudEgressBlockedError(
                f"Cloud egress is not opted in for provider {provider_code!r} ({cfg.config_name!r})."
            )
        return cfg

    async def authorize_and_prepare_body(
        self,
        *,
        user_id: UUID,
        provider_code: str,
        provider_payload: dict[str, Any],
        config_id: UUID | None = None,
        config_name: str = "default",
    ) -> tuple[LlmProviderConfig, bytes]:
        """Verify dual egress opt-in and scrub the final provider payload immediately before send."""
        cfg = await self.resolve_authorized_config(
            user_id=user_id,
            provider_code=provider_code,
            config_id=config_id,
            config_name=config_name,
        )
        body_bytes = scrub_outbound_payload(provider_payload)
        return cfg, body_bytes
