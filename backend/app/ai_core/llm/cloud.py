"""Gated BYOK cloud LLM adapters: Gemini, Anthropic, and OpenAI-compatible (Stage B2)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher
from app.accounting.services.market_data_providers.errors import (
    ProviderAuthError,
    ProviderDataValidationError,
    ProviderRateLimitError,
    ProviderSsrfBlockedError,
    ProviderTransientError,
)
from app.accounting.services.market_data_providers.http_client import (
    SecureProviderHttpClient,
    validate_outbound_https_url,
)
from app.ai_core.credentials import LlmProviderConfigService
from app.ai_core.errors import (
    LlmProviderAuthError,
    LlmProviderRateLimitError,
    LlmProviderTimeoutError,
    LlmProviderTransientError,
    LlmResponseValidationError,
    LlmSsrfBlockedError,
)
from app.ai_core.llm.base import (
    MAX_MESSAGES,
    MAX_RESPONSE_BYTES,
    LlmRequest,
    LlmResponse,
    LlmUsage,
    normalize_finish_reason,
    validate_structured_json,
)
from app.ai_core.llm.egress import CloudEgressGate
from app.config.settings import Settings


class _BaseCloudLlmAdapter:
    """Shared gated execution, retry, and error-mapping base for cloud BYOK adapters."""

    provider_code: str
    _allowed_hosts: frozenset[str]

    def __init__(
        self,
        *,
        db: AsyncSession,
        settings: Settings,
        keyring: KeyringSecretCipher,
        user_id: UUID,
        config_id: UUID | None = None,
        config_name: str = "default",
        http_client: SecureProviderHttpClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        dns_resolver: Callable[[str, int], list[Any]] | None = None,
        timeout_seconds: float = 60.0,
        max_attempts: int = 2,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self._db = db
        self._settings = settings
        self._keyring = keyring
        self._user_id = user_id
        self._config_id = config_id
        self._config_name = config_name
        self._http = http_client or SecureProviderHttpClient(
            allowed_hosts=self._allowed_hosts,
            connect_timeout=5.0,
            read_timeout=timeout_seconds,
            transport=transport,
            dns_resolver=dns_resolver,
        )
        self._gate = CloudEgressGate(db, settings=settings)
        self._cred_svc = LlmProviderConfigService(db, keyring)
        self._max_attempts = max(1, max_attempts)
        self._max_response_bytes = max_response_bytes

    @property
    def is_local(self) -> bool:
        return False

    def _build_provider_payload(self, request: LlmRequest, *, model: str) -> dict[str, Any]:
        raise NotImplementedError

    def _build_endpoint_and_headers(
        self, *, api_key: str, model: str, endpoint_url: str | None
    ) -> tuple[str, dict[str, str]]:
        raise NotImplementedError

    def _normalize_response(
        self,
        raw: Any,
        *,
        model: str,
        schema: dict[str, Any] | None,
        latency_ms: float,
    ) -> LlmResponse:
        raise NotImplementedError

    async def generate(self, request: LlmRequest) -> LlmResponse:
        ordered = request.to_ordered_messages()
        if len(ordered) > MAX_MESSAGES:
            raise LlmResponseValidationError(
                f"Request exceeds maximum message count ({MAX_MESSAGES})."
            )

        last_exc: Exception | None = None
        for attempt in range(1, self._max_attempts + 1):
            # Resolve owned config & effective model first, then re-verify dual egress gate
            # and scrub the final provider payload on EVERY attempt before transmission.
            cfg = await self._gate.resolve_authorized_config(
                user_id=self._user_id,
                provider_code=self.provider_code,
                config_id=self._config_id,
                config_name=self._config_name,
            )
            effective_model = request.model.strip() or cfg.default_model
            payload_dict = self._build_provider_payload(request, model=effective_model)
            cfg, scrubbed_body = await self._gate.authorize_and_prepare_body(
                user_id=self._user_id,
                provider_code=self.provider_code,
                provider_payload=payload_dict,
                config_id=self._config_id,
                config_name=self._config_name,
            )
            api_key = await self._cred_svc.resolve_cloud_api_key(
                user_id=self._user_id,
                provider_code=self.provider_code,
                config_name=cfg.config_name,
            )
            url, headers = self._build_endpoint_and_headers(
                api_key=api_key,
                model=effective_model,
                endpoint_url=cfg.endpoint_url,
            )

            start = time.perf_counter()
            try:
                raw_json = await self._http.post_json(
                    url,
                    headers=headers,
                    content=scrubbed_body,
                    max_response_bytes=self._max_response_bytes,
                )
                elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
                return self._normalize_response(
                    raw_json,
                    model=effective_model,
                    schema=request.response_json_schema,
                    latency_ms=elapsed_ms,
                )
            except ProviderSsrfBlockedError as exc:
                raise LlmSsrfBlockedError(str(exc)) from exc
            except ProviderAuthError as exc:
                raise LlmProviderAuthError(
                    f"{self.provider_code} authentication rejected."
                ) from exc
            except ProviderDataValidationError as exc:
                raise LlmResponseValidationError(str(exc)) from exc
            except ProviderRateLimitError as exc:
                last_exc = LlmProviderRateLimitError(str(exc))
            except ProviderTransientError as exc:
                if exc.failure_category == "HTTP_TIMEOUT":
                    last_exc = LlmProviderTimeoutError(
                        f"{self.provider_code} request timed out."
                    )
                else:
                    last_exc = LlmProviderTransientError(str(exc))
            except ValueError as exc:
                raise LlmResponseValidationError(
                    f"{self.provider_code} returned invalid JSON."
                ) from exc

            if attempt < self._max_attempts:
                await asyncio.sleep(0.05 * attempt)

        assert last_exc is not None
        raise last_exc


class GeminiAdapter(_BaseCloudLlmAdapter):
    """Google Gemini REST API adapter (key in x-goog-api-key header, never in URL/body)."""

    provider_code = "gemini"
    _allowed_hosts = frozenset({"generativelanguage.googleapis.com"})

    def _build_provider_payload(self, request: LlmRequest, *, model: str) -> dict[str, Any]:
        ordered = request.to_ordered_messages()
        system_parts: list[dict[str, str]] = []
        contents: list[dict[str, Any]] = []
        for msg in ordered:
            if msg["role"] in {"system", "developer"}:
                system_parts.append({"text": msg["content"]})
            else:
                g_role = "model" if msg["role"] == "assistant" else "user"
                contents.append({"role": g_role, "parts": [{"text": msg["content"]}]})

        gen_cfg: dict[str, Any] = {
            "temperature": request.temperature,
            "maxOutputTokens": request.max_tokens,
        }
        if request.response_json_schema is not None:
            gen_cfg["responseMimeType"] = "application/json"
            gen_cfg["responseSchema"] = request.response_json_schema

        body: dict[str, Any] = {
            "contents": contents or [{"role": "user", "parts": [{"text": ""}]}],
            "generationConfig": gen_cfg,
        }
        if system_parts:
            body["systemInstruction"] = {"parts": system_parts}
        return body

    def _build_endpoint_and_headers(
        self, *, api_key: str, model: str, endpoint_url: str | None
    ) -> tuple[str, dict[str, str]]:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        return url, {"x-goog-api-key": api_key, "Content-Type": "application/json"}

    def _normalize_response(
        self,
        raw: Any,
        *,
        model: str,
        schema: dict[str, Any] | None,
        latency_ms: float,
    ) -> LlmResponse:
        if not isinstance(raw, dict):
            raise LlmResponseValidationError("Gemini response must be a JSON object.")
        candidates = raw.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise LlmResponseValidationError("Gemini response missing candidates.")
        first = candidates[0] if isinstance(candidates[0], dict) else {}
        content_obj = first.get("content") if isinstance(first.get("content"), dict) else {}
        parts = content_obj.get("parts") if isinstance(content_obj.get("parts"), list) else []
        texts = [p.get("text", "") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
        content_text = "\n".join(texts).strip()
        if not content_text:
            raise LlmResponseValidationError("Gemini response contained empty text.")

        um = raw.get("usageMetadata") if isinstance(raw.get("usageMetadata"), dict) else {}
        usage = LlmUsage(
            prompt_tokens=um.get("promptTokenCount") if isinstance(um.get("promptTokenCount"), int) else None,
            completion_tokens=um.get("candidatesTokenCount") if isinstance(um.get("candidatesTokenCount"), int) else None,
            total_tokens=um.get("totalTokenCount") if isinstance(um.get("totalTokenCount"), int) else None,
        )
        finish = normalize_finish_reason(first.get("finishReason"))
        parsed_json = validate_structured_json(content_text, schema=schema)
        return LlmResponse(
            provider_code="gemini",
            model=model,
            content_text=content_text,
            parsed_json=parsed_json,
            usage=usage,
            finish_reason=finish,
            cloud_egress_used=True,
            egress_scrubbed=True,
            latency_ms=latency_ms,
        )


class AnthropicAdapter(_BaseCloudLlmAdapter):
    """Anthropic Claude Messages API adapter (key in x-api-key header)."""

    provider_code = "anthropic"
    _allowed_hosts = frozenset({"api.anthropic.com"})

    def _build_provider_payload(self, request: LlmRequest, *, model: str) -> dict[str, Any]:
        ordered = request.to_ordered_messages()
        system_blocks: list[str] = []
        messages: list[dict[str, str]] = []
        for msg in ordered:
            if msg["role"] in {"system", "developer"}:
                system_blocks.append(msg["content"])
            else:
                a_role = "assistant" if msg["role"] == "assistant" else "user"
                messages.append({"role": a_role, "content": msg["content"]})

        body: dict[str, Any] = {
            "model": model,
            "max_tokens": request.max_tokens,
            "temperature": request.temperature,
            "messages": messages or [{"role": "user", "content": ""}],
        }
        if system_blocks:
            body["system"] = "\n\n".join(system_blocks)
        return body

    def _build_endpoint_and_headers(
        self, *, api_key: str, model: str, endpoint_url: str | None
    ) -> tuple[str, dict[str, str]]:
        return (
            "https://api.anthropic.com/v1/messages",
            {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
        )

    def _normalize_response(
        self,
        raw: Any,
        *,
        model: str,
        schema: dict[str, Any] | None,
        latency_ms: float,
    ) -> LlmResponse:
        if not isinstance(raw, dict):
            raise LlmResponseValidationError("Anthropic response must be a JSON object.")
        blocks = raw.get("content")
        if not isinstance(blocks, list) or not blocks:
            raise LlmResponseValidationError("Anthropic response missing content blocks.")
        texts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
        content_text = "\n".join(texts).strip()
        if not content_text:
            raise LlmResponseValidationError("Anthropic response contained empty text.")

        u = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
        in_tok = u.get("input_tokens") if isinstance(u.get("input_tokens"), int) else None
        out_tok = u.get("output_tokens") if isinstance(u.get("output_tokens"), int) else None
        tot_tok = (in_tok + out_tok) if (in_tok is not None and out_tok is not None) else None
        usage = LlmUsage(prompt_tokens=in_tok, completion_tokens=out_tok, total_tokens=tot_tok)
        finish = normalize_finish_reason(raw.get("stop_reason"))
        parsed_json = validate_structured_json(content_text, schema=schema)
        return LlmResponse(
            provider_code="anthropic",
            model=str(raw.get("model") or model),
            content_text=content_text,
            parsed_json=parsed_json,
            usage=usage,
            finish_reason=finish,
            cloud_egress_used=True,
            egress_scrubbed=True,
            latency_ms=latency_ms,
        )


class OpenAICompatibleAdapter(_BaseCloudLlmAdapter):
    """OpenAI-compatible Chat Completions adapter with strict HTTPS + SSRF endpoint validation."""

    provider_code = "openai_compatible"

    def __init__(
        self,
        *,
        endpoint_url: str,
        db: AsyncSession,
        settings: Settings,
        keyring: KeyringSecretCipher,
        user_id: UUID,
        config_id: UUID | None = None,
        config_name: str = "default",
        http_client: SecureProviderHttpClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        dns_resolver: Callable[[str, int], list[Any]] | None = None,
        timeout_seconds: float = 60.0,
        max_attempts: int = 2,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        parsed = urlsplit(endpoint_url.strip())
        if not parsed.hostname:
            raise LlmSsrfBlockedError("OpenAI-compatible endpoint_url must include a hostname.")
        host = parsed.hostname.lower()
        self._allowed_hosts = frozenset({host})
        try:
            validate_outbound_https_url(endpoint_url.strip(), allowed_hosts=self._allowed_hosts)
        except ProviderSsrfBlockedError as exc:
            raise LlmSsrfBlockedError(str(exc)) from exc
        self._configured_endpoint_url = endpoint_url.strip().rstrip("/")
        super().__init__(
            db=db,
            settings=settings,
            keyring=keyring,
            user_id=user_id,
            config_id=config_id,
            config_name=config_name,
            http_client=http_client,
            transport=transport,
            dns_resolver=dns_resolver,
            timeout_seconds=timeout_seconds,
            max_attempts=max_attempts,
            max_response_bytes=max_response_bytes,
        )

    def _build_provider_payload(self, request: LlmRequest, *, model: str) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": model,
            "messages": request.to_ordered_messages(),
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
        }
        if request.response_json_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "riaan_structured_output",
                    "strict": True,
                    "schema": request.response_json_schema,
                },
            }
        return body

    def _build_endpoint_and_headers(
        self, *, api_key: str, model: str, endpoint_url: str | None
    ) -> tuple[str, dict[str, str]]:
        target_base = (endpoint_url or self._configured_endpoint_url).strip().rstrip("/")
        target_url = (
            target_base
            if target_base.endswith("/chat/completions")
            else f"{target_base}/chat/completions"
        )
        return (
            target_url,
            {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
        )

    def _normalize_response(
        self,
        raw: Any,
        *,
        model: str,
        schema: dict[str, Any] | None,
        latency_ms: float,
    ) -> LlmResponse:
        if not isinstance(raw, dict):
            raise LlmResponseValidationError("OpenAI-compatible response must be a JSON object.")
        choices = raw.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LlmResponseValidationError("OpenAI-compatible response missing choices.")
        first = choices[0] if isinstance(choices[0], dict) else {}
        msg = first.get("message") if isinstance(first.get("message"), dict) else {}
        content = msg.get("content")
        if not isinstance(content, str) or not content.strip():
            raise LlmResponseValidationError("OpenAI-compatible response contained empty content.")

        u = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
        usage = LlmUsage(
            prompt_tokens=u.get("prompt_tokens") if isinstance(u.get("prompt_tokens"), int) else None,
            completion_tokens=u.get("completion_tokens") if isinstance(u.get("completion_tokens"), int) else None,
            total_tokens=u.get("total_tokens") if isinstance(u.get("total_tokens"), int) else None,
        )
        finish = normalize_finish_reason(first.get("finish_reason"))
        parsed_json = validate_structured_json(content, schema=schema)
        return LlmResponse(
            provider_code="openai_compatible",
            model=str(raw.get("model") or model),
            content_text=content,
            parsed_json=parsed_json,
            usage=usage,
            finish_reason=finish,
            cloud_egress_used=True,
            egress_scrubbed=True,
            latency_ms=latency_ms,
        )
