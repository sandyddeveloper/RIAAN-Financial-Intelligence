"""Domain errors for Phase B RIAAN Core AI."""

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
