"""Stage B2 LLM client adapters, serialized local queue, and cloud-egress PII gate."""

from app.ai_core.llm.base import (
    MAX_MESSAGES,
    MAX_PROMPT_CHARS,
    MAX_RESPONSE_BYTES,
    FinishReason,
    LlmClient,
    LlmMessage,
    LlmRequest,
    LlmResponse,
    LlmUsage,
)
from app.ai_core.llm.cloud import (
    AnthropicAdapter,
    GeminiAdapter,
    OpenAICompatibleAdapter,
)
from app.ai_core.llm.egress import (
    CloudEgressGate,
    scrub_outbound_payload,
    verify_no_residual_pii,
)
from app.ai_core.llm.ollama import (
    OllamaAdapter,
    SerializedOllamaQueue,
    validate_and_resolve_loopback,
)

__all__ = [
    "AnthropicAdapter",
    "CloudEgressGate",
    "FinishReason",
    "GeminiAdapter",
    "LlmClient",
    "LlmMessage",
    "LlmRequest",
    "LlmResponse",
    "LlmUsage",
    "MAX_MESSAGES",
    "MAX_PROMPT_CHARS",
    "MAX_RESPONSE_BYTES",
    "OllamaAdapter",
    "OpenAICompatibleAdapter",
    "SerializedOllamaQueue",
    "scrub_outbound_payload",
    "validate_and_resolve_loopback",
    "verify_no_residual_pii",
]
