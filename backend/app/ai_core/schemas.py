"""Strict Pydantic v2 schemas and endpoint validation for Stage B4 AI APIs."""

from __future__ import annotations

import ipaddress
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.accounting.services.market_data_providers.errors import ProviderSsrfBlockedError
from app.accounting.services.market_data_providers.http_client import (
    validate_outbound_https_url,
    validate_resolved_ip,
)
from app.ai_core.errors import LlmSsrfBlockedError

LlmProviderCode = Literal["ollama", "gemini", "anthropic", "openai_compatible"]
CloudLlmProviderCode = Literal["gemini", "anthropic", "openai_compatible"]
ResearchRunStatus = Literal["running", "completed", "degraded", "failed", "cancelled"]


def validate_configured_endpoint_url(
    *,
    provider_code: str,
    endpoint_url: str | None,
) -> str | None:
    """Validate provider endpoint_url syntactically & against IP-literal SSRF at config time."""
    if endpoint_url is None:
        return None
    cleaned = endpoint_url.strip()
    if not cleaned:
        return None

    parsed = urlsplit(cleaned)
    if parsed.username or parsed.password:
        raise LlmSsrfBlockedError("Embedded credentials in endpoint_url are forbidden.")
    if not parsed.hostname:
        raise LlmSsrfBlockedError("endpoint_url must include a valid hostname.")

    host = parsed.hostname.lower()
    if provider_code == "ollama":
        if parsed.scheme.lower() not in {"http", "https"}:
            raise LlmSsrfBlockedError(
                "Ollama endpoint_url must use http:// or https://."
            )
        # If an IP literal is provided, ensure it is loopback.
        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if not addr.is_loopback:
                raise LlmSsrfBlockedError(
                    f"Ollama endpoint_url IP literal {host!r} must be loopback."
                )
        return cleaned.rstrip("/")

    if provider_code == "openai_compatible":
        try:
            validate_outbound_https_url(cleaned, allowed_hosts=frozenset({host}))
        except ProviderSsrfBlockedError as exc:
            raise LlmSsrfBlockedError(str(exc)) from exc
        # If an IP literal is provided, verify it is globally routable immediately.
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            try:
                validate_resolved_ip(host)
            except ProviderSsrfBlockedError as exc:
                raise LlmSsrfBlockedError(str(exc)) from exc
        return cleaned.rstrip("/")

    raise LlmSsrfBlockedError(
        f"Custom endpoint_url is not supported for provider {provider_code!r}."
    )


class ConfigureOllamaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_model: str = Field(min_length=1, max_length=120)
    endpoint_url: str | None = Field(default=None, max_length=512)
    config_name: str = Field(default="default", min_length=1, max_length=64)

    @field_validator("endpoint_url")
    @classmethod
    def _check_endpoint(cls, value: str | None) -> str | None:
        return validate_configured_endpoint_url(
            provider_code="ollama", endpoint_url=value
        )


class RotateCloudCredentialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key: str = Field(min_length=8, max_length=1024)
    default_model: str = Field(min_length=1, max_length=120)
    config_name: str = Field(default="default", min_length=1, max_length=64)
    endpoint_url: str | None = Field(default=None, max_length=512)
    cloud_egress_allowed: bool | None = None


class DeactivateCloudCredentialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    config_name: str = Field(default="default", min_length=1, max_length=64)


class LlmProviderConfigOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    user_id: UUID
    provider_code: str
    config_name: str
    is_local: bool
    endpoint_url: str | None
    default_model: str
    cloud_egress_allowed: bool
    has_credential: bool
    credential_version: int
    encryption_key_version: int | None
    key_fingerprint: str | None
    is_active: bool
    rotated_at: datetime | None
    deactivated_at: datetime | None


class CreateResearchRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query_text: str = Field(min_length=1, max_length=8000)
    portfolio_id: UUID | None = None
    provider_code: LlmProviderCode = "ollama"
    config_name: str = Field(default="default", min_length=1, max_length=64)
    model: str | None = Field(default=None, min_length=1, max_length=120)
    allowed_tools: list[str] = Field(default_factory=list, max_length=16)
    skill_names: list[str] = Field(default_factory=list, max_length=16)
    include_memory: bool = True
    max_iterations: int = Field(default=6, ge=1, le=6)
    timeout_seconds: float = Field(default=60.0, gt=0.0, le=300.0)
    stall_timeout_seconds: float = Field(default=20.0, gt=0.0, le=120.0)
    async_execution: bool = False

    @field_validator("query_text")
    @classmethod
    def _strip_query(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("query_text cannot be blank.")
        return cleaned

    @field_validator("allowed_tools")
    @classmethod
    def _reject_wildcard_tools(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = item.strip()
            if not cleaned:
                continue
            if cleaned == "*":
                raise ValueError("Wildcard '*' is forbidden in allowed_tools.")
            if cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
        return out


class EvidenceEntryOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    evidence_code: str
    tool_name: str
    source_type: str
    source_ref: str
    data_sha256: str
    as_of_timestamp: datetime


class ResearchRunOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    user_id: UUID
    portfolio_id: UUID | None
    provider_config_id: UUID | None
    llm_provider: str
    llm_model: str
    cloud_egress_used: bool
    query_sha256: str
    status: ResearchRunStatus
    stall_triggered: bool
    recommendation_sha256: str | None
    error_code: str | None
    error_summary: str | None
    created_at: datetime
    completed_at: datetime | None
    recommendation: dict[str, Any] | None = None
    evidence_count: int = 0


class ResearchRunDetailOutput(ResearchRunOutput):
    model_config = ConfigDict(extra="forbid")

    evidence_entries: list[EvidenceEntryOutput] = Field(default_factory=list)


class CancelResearchRunOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    status: ResearchRunStatus
    cancelled: bool
    completed_at: datetime | None


class UpsertMemoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    memory_key: str = Field(min_length=1, max_length=120)
    content_text: str = Field(min_length=1, max_length=8000)
    tags: list[str] = Field(default_factory=list, max_length=20)
    portfolio_id: UUID | None = None
    source_run_id: UUID | None = None


class MemoryEntryOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    user_id: UUID
    portfolio_id: UUID | None
    source_run_id: UUID | None
    memory_key: str
    content_text: str
    content_sha256: str
    tags: list[str]
    created_at: datetime
    updated_at: datetime
