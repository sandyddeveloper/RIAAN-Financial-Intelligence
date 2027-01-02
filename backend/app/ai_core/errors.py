"""Domain errors for Phase B RIAAN Core AI (Stages B1 & B2)."""

from __future__ import annotations

from app.core.exceptions import RiaanError


class LlmConfigurationError(RiaanError):
    status_code = 422
    error_code = "LLM_CONFIGURATION_ERROR"


class LlmCredentialNotFoundError(RiaanError):
    status_code = 404
    error_code = "LLM_CREDENTIAL_NOT_FOUND"


class LlmCredentialDecryptionError(RiaanError):
    status_code = 500
    error_code = "LLM_CREDENTIAL_DECRYPTION_ERROR"


class CloudEgressBlockedError(RiaanError):
    status_code = 403
    error_code = "CLOUD_EGRESS_BLOCKED"


class PiiEgressViolationError(RiaanError):
    status_code = 422
    error_code = "PII_EGRESS_VIOLATION"


class LlmSsrfBlockedError(RiaanError):
    status_code = 422
    error_code = "LLM_SSRF_BLOCKED"


class LlmProviderAuthError(RiaanError):
    status_code = 502
    error_code = "LLM_PROVIDER_AUTH_ERROR"


class LlmProviderRateLimitError(RiaanError):
    status_code = 429
    error_code = "LLM_PROVIDER_RATE_LIMIT"


class LlmProviderTimeoutError(RiaanError):
    status_code = 504
    error_code = "LLM_PROVIDER_TIMEOUT"


class LlmProviderTransientError(RiaanError):
    status_code = 502
    error_code = "LLM_PROVIDER_TRANSIENT_ERROR"


class LlmResponseValidationError(RiaanError):
    status_code = 502
    error_code = "LLM_RESPONSE_VALIDATION_ERROR"


class ToolFirewallError(RiaanError):
    status_code = 422
    error_code = "TOOL_FIREWALL_ERROR"


class ToolForbiddenError(RiaanError):
    status_code = 403
    error_code = "TOOL_FORBIDDEN"


class EvidenceValidationError(RiaanError):
    status_code = 422
    error_code = "EVIDENCE_VALIDATION_ERROR"


class PiiMemoryBlockedError(RiaanError):
    status_code = 422
    error_code = "PII_MEMORY_BLOCKED"


class SkillLoadError(RiaanError):
    status_code = 422
    error_code = "SKILL_LOAD_ERROR"
