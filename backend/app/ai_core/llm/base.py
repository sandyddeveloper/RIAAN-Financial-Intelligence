"""Unified LLMClient protocol, request/response contracts, and normalization helpers (Stage B2)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from app.ai_core.errors import LlmResponseValidationError

MAX_PROMPT_CHARS = 64_000
MAX_MESSAGES = 64
MAX_RESPONSE_BYTES = 1_048_576

FinishReason = Literal["stop", "length", "content_filter", "error", "unknown"]


@dataclass(frozen=True)
class LlmMessage:
    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str
    name: str | None = None
    tool_call_id: str | None = None


@dataclass(frozen=True)
class LlmRequest:
    messages: tuple[LlmMessage, ...]
    model: str
    temperature: float = 0.0
    max_tokens: int = 2048
    response_json_schema: dict[str, Any] | None = None
    tool_outputs: tuple[dict[str, Any], ...] = ()
    memory_context: tuple[str, ...] = ()
    evidence_context: tuple[dict[str, Any], ...] = ()
    skill_context: tuple[str, ...] = ()
    conversation_history: tuple[LlmMessage, ...] = ()

    def to_ordered_messages(self) -> list[dict[str, str]]:
        """Assemble system/context/history/user messages into a normalized message list."""
        out: list[dict[str, str]] = []
        for msg in self.messages:
            out.append({"role": msg.role, "content": msg.content})
        for msg in self.conversation_history:
            out.append({"role": msg.role, "content": msg.content})
        if self.skill_context:
            out.append(
                {
                    "role": "system",
                    "content": "\n\n".join(self.skill_context),
                }
            )
        if self.memory_context:
            out.append(
                {
                    "role": "system",
                    "content": "\n".join(self.memory_context),
                }
            )
        if self.evidence_context:
            out.append(
                {
                    "role": "user",
                    "content": json.dumps(list(self.evidence_context), ensure_ascii=False),
                }
            )
        if self.tool_outputs:
            out.append(
                {
                    "role": "user",
                    "content": json.dumps(list(self.tool_outputs), ensure_ascii=False),
                }
            )
        return out


@dataclass(frozen=True)
class LlmUsage:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


@dataclass(frozen=True)
class LlmResponse:
    provider_code: str
    model: str
    content_text: str
    parsed_json: dict[str, Any] | None = None
    usage: LlmUsage = field(default_factory=LlmUsage)
    finish_reason: FinishReason = "unknown"
    cloud_egress_used: bool = False
    egress_scrubbed: bool = False
    latency_ms: float = 0.0


def normalize_finish_reason(raw: str | None) -> FinishReason:
    """Normalize provider-specific finish reasons into a canonical FinishReason."""
    if not raw:
        return "unknown"
    val = raw.strip().lower()
    if val in {"stop", "end_turn", "stop_sequence", "complete", "completed"}:
        return "stop"
    if val in {"length", "max_tokens", "max_output_tokens"}:
        return "length"
    if val in {"content_filter", "safety", "recitation", "blocklist", "prohibited_content"}:
        return "content_filter"
    if val in {"error", "failed"}:
        return "error"
    return "unknown"


def validate_structured_json(
    content_text: str, *, schema: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Parse and validate structured JSON output when response_json_schema is requested."""
    if schema is None:
        return None
    stripped = content_text.strip()
    if not stripped:
        raise LlmResponseValidationError("LLM returned empty content for structured JSON output.")
    try:
        parsed = json.loads(stripped)
    except ValueError as exc:
        raise LlmResponseValidationError("LLM returned invalid JSON for structured output.") from exc
    if not isinstance(parsed, dict):
        raise LlmResponseValidationError("Structured LLM JSON output must be a JSON object.")

    required = schema.get("required")
    if isinstance(required, list):
        missing = [k for k in required if k not in parsed]
        if missing:
            raise LlmResponseValidationError(
                f"Structured LLM JSON output missing required fields: {missing}."
            )
    props = schema.get("properties")
    if isinstance(props, dict):
        for key, prop_spec in props.items():
            if key not in parsed or not isinstance(prop_spec, dict):
                continue
            expected_type = prop_spec.get("type")
            val = parsed[key]
            if expected_type == "string" and not isinstance(val, str):
                raise LlmResponseValidationError(f"Structured JSON field {key!r} must be string.")
            if expected_type == "boolean" and not isinstance(val, bool):
                raise LlmResponseValidationError(f"Structured JSON field {key!r} must be boolean.")
            if expected_type == "integer" and (not isinstance(val, int) or isinstance(val, bool)):
                raise LlmResponseValidationError(f"Structured JSON field {key!r} must be integer.")
            if expected_type == "number" and (
                not isinstance(val, (int, float)) or isinstance(val, bool)
            ):
                raise LlmResponseValidationError(f"Structured JSON field {key!r} must be number.")
            if expected_type == "array" and not isinstance(val, list):
                raise LlmResponseValidationError(f"Structured JSON field {key!r} must be array.")
            if expected_type == "object" and not isinstance(val, dict):
                raise LlmResponseValidationError(f"Structured JSON field {key!r} must be object.")
    return parsed


@runtime_checkable
class LlmClient(Protocol):
    """Unified async LLM client protocol for local Ollama and gated cloud BYOK adapters."""

    @property
    def provider_code(self) -> str: ...

    @property
    def is_local(self) -> bool: ...

    async def generate(self, request: LlmRequest) -> LlmResponse: ...
