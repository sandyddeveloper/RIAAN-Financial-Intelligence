"""Serialized local Ollama queue, loopback DNS-pinning guard, and OllamaAdapter (Stage B2)."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.accounting.services.market_data_providers.errors import (
    ProviderDataValidationError,
    ProviderSsrfBlockedError,
    ProviderTransientError,
)
from app.accounting.services.market_data_providers.http_client import SecureProviderHttpClient
from app.ai_core.errors import (
    LlmProviderTimeoutError,
    LlmProviderTransientError,
    LlmResponseValidationError,
    LlmSsrfBlockedError,
)
from app.ai_core.llm.base import (
    MAX_MESSAGES,
    MAX_PROMPT_CHARS,
    MAX_RESPONSE_BYTES,
    LlmRequest,
    LlmResponse,
    LlmUsage,
    normalize_finish_reason,
    validate_structured_json,
)
from app.config.settings import Settings

T = TypeVar("T")


class SerializedOllamaQueue:
    """Bounded-wait semaphore queue serializing local Ollama inference (default concurrency=1)."""

    def __init__(
        self,
        *,
        max_concurrency: int = 1,
        queue_wait_timeout_seconds: float = 30.0,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1.")
        self._sem = asyncio.Semaphore(max_concurrency)
        self._queue_wait_timeout_seconds = queue_wait_timeout_seconds

    async def run(self, operation: Callable[[], Awaitable[T]]) -> T:
        """Acquire semaphore with bounded wait; release ONLY if acquisition succeeded."""
        acquired = False
        try:
            try:
                await asyncio.wait_for(
                    self._sem.acquire(), timeout=self._queue_wait_timeout_seconds
                )
                acquired = True
            except TimeoutError as exc:
                raise LlmProviderTimeoutError(
                    "Timed out waiting in local Ollama inference queue."
                ) from exc
            return await operation()
        finally:
            if acquired:
                self._sem.release()


def validate_and_resolve_loopback(
    base_url: str,
    *,
    dns_resolver: Callable[[str, int], list[Any]] | None = None,
) -> tuple[str, str, int, str]:
    """Validate loopback URL and ensure EVERY resolved IP address is loopback."""
    parsed = urlsplit(base_url.strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise LlmSsrfBlockedError("Ollama base_url must be a valid http:// or https:// URL.")
    if parsed.username or parsed.password:
        raise LlmSsrfBlockedError("Embedded credentials in Ollama base_url are forbidden.")

    hostname = parsed.hostname.lower()
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)

    resolver = dns_resolver or (
        lambda h, p: socket.getaddrinfo(h, p, type=socket.SOCK_STREAM)
    )
    try:
        infos = resolver(hostname, port)
    except OSError as exc:
        raise LlmSsrfBlockedError(f"Failed to resolve Ollama host {hostname!r}.") from exc

    if not infos:
        raise LlmSsrfBlockedError(f"DNS returned no addresses for Ollama host {hostname!r}.")

    pinned_ip: str | None = None
    for info in infos:
        ip_str = info[4][0]
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise LlmSsrfBlockedError(f"Invalid IP resolved for Ollama: {ip_str!r}") from exc
        if not addr.is_loopback:
            raise LlmSsrfBlockedError(
                f"Local Ollama resolved to non-loopback address {ip_str!r}; blocked for zero-egress safety."
            )
        if pinned_ip is None:
            pinned_ip = ip_str

    assert pinned_ip is not None
    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    pinned_netloc = f"{ip_host}:{port}" if parsed.port else ip_host
    pinned_base = urlunsplit((parsed.scheme.lower(), pinned_netloc, parsed.path.rstrip("/"), "", ""))
    return pinned_base, parsed.netloc, port, hostname


class OllamaAdapter:
    """Zero-egress local-first Ollama adapter with serialized queue and loopback DNS pinning."""

    def __init__(
        self,
        *,
        settings: Settings,
        endpoint_url: str | None = None,
        queue: SerializedOllamaQueue | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        dns_resolver: Callable[[str, int], list[Any]] | None = None,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self._settings = settings
        self._endpoint_url = endpoint_url.strip().rstrip("/") if endpoint_url else None
        self._queue = queue or SerializedOllamaQueue(
            max_concurrency=settings.ollama_max_concurrency,
            queue_wait_timeout_seconds=float(settings.ollama_timeout_seconds),
        )
        self._transport = transport
        self._dns_resolver = dns_resolver
        self._max_response_bytes = max_response_bytes

    @property
    def provider_code(self) -> str:
        return "ollama"

    @property
    def is_local(self) -> bool:
        return True

    async def generate(self, request: LlmRequest) -> LlmResponse:
        ordered_messages = request.to_ordered_messages()
        if len(ordered_messages) > MAX_MESSAGES:
            raise LlmResponseValidationError(
                f"Request exceeds maximum message count ({MAX_MESSAGES})."
            )
        total_chars = sum(len(m["content"]) for m in ordered_messages)
        if total_chars > MAX_PROMPT_CHARS:
            raise LlmResponseValidationError(
                f"Request exceeds maximum prompt characters ({MAX_PROMPT_CHARS})."
            )

        payload: dict[str, Any] = {
            "model": request.model or self._settings.ollama_default_model,
            "messages": ordered_messages,
            "stream": False,
            "options": {
                "temperature": request.temperature,
                "num_predict": request.max_tokens,
            },
        }
        if request.response_json_schema is not None:
            payload["format"] = request.response_json_schema

        body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        async def _infer() -> LlmResponse:
            start = time.perf_counter()
            raw_json = await self._send_chat_request(body_bytes)
            elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
            return self._normalize_response(
                raw_json,
                model=payload["model"],
                schema=request.response_json_schema,
                latency_ms=elapsed_ms,
            )

        return await self._queue.run(_infer)

    async def _send_chat_request(self, body_bytes: bytes) -> Any:
        base_url = (self._endpoint_url or self._settings.ollama_base_url).strip().rstrip("/")
        if self._settings.ollama_allow_non_loopback:
            parsed = urlsplit(base_url)
            if parsed.scheme.lower() != "https" or not parsed.hostname:
                raise LlmSsrfBlockedError(
                    "Non-loopback Ollama requires https:// URL."
                )
            http = SecureProviderHttpClient(
                allowed_hosts=frozenset({parsed.hostname.lower()}),
                connect_timeout=5.0,
                read_timeout=float(self._settings.ollama_timeout_seconds),
                transport=self._transport,
                dns_resolver=self._dns_resolver,
            )
            try:
                return await http.post_json(
                    f"{base_url}/api/chat",
                    content=body_bytes,
                    max_response_bytes=self._max_response_bytes,
                )
            except ProviderSsrfBlockedError as exc:
                raise LlmSsrfBlockedError(str(exc)) from exc
            except ProviderDataValidationError as exc:
                raise LlmResponseValidationError(str(exc)) from exc
            except ProviderTransientError as exc:
                if exc.failure_category == "HTTP_TIMEOUT":
                    raise LlmProviderTimeoutError("Local Ollama request timed out.") from exc
                raise LlmProviderTransientError(str(exc)) from exc

        pinned_base, host_header, _port, _hostname = validate_and_resolve_loopback(
            base_url, dns_resolver=self._dns_resolver
        )
        chat_url = f"{pinned_base}/api/chat"
        timeout = httpx.Timeout(
            connect=5.0,
            read=float(self._settings.ollama_timeout_seconds),
            write=10.0,
            pool=5.0,
        )
        client_kwargs: dict[str, Any] = {
            "timeout": timeout,
            "follow_redirects": False,
            "trust_env": False,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                async with client.stream(
                    "POST",
                    chat_url,
                    headers={"Host": host_header, "Content-Type": "application/json"},
                    content=body_bytes,
                ) as resp:
                    if 300 <= resp.status_code < 400:
                        raise LlmSsrfBlockedError(
                            f"Ollama redirect ({resp.status_code}) blocked."
                        )
                    if resp.status_code >= 500:
                        raise LlmProviderTransientError(
                            f"Ollama server error ({resp.status_code})."
                        )
                    if resp.status_code >= 400:
                        raise LlmResponseValidationError(
                            f"Ollama client error ({resp.status_code})."
                        )
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > self._max_response_bytes:
                            raise LlmResponseValidationError(
                                f"Ollama response exceeded max_response_bytes ({self._max_response_bytes})."
                            )
            return json.loads(bytes(buf).decode("utf-8"))
        except httpx.TimeoutException as exc:
            raise LlmProviderTimeoutError("Ollama request timed out.") from exc
        except httpx.TransportError as exc:
            raise LlmProviderTransientError(
                f"Ollama transport error: {type(exc).__name__}"
            ) from exc
        except (ValueError, UnicodeDecodeError) as exc:
            raise LlmResponseValidationError("Ollama returned malformed JSON response.") from exc

    def _normalize_response(
        self,
        raw: Any,
        *,
        model: str,
        schema: dict[str, Any] | None,
        latency_ms: float,
    ) -> LlmResponse:
        if not isinstance(raw, dict):
            raise LlmResponseValidationError("Ollama response must be a JSON object.")
        msg = raw.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise LlmResponseValidationError("Ollama response contained empty message content.")

        prompt_tok = raw.get("prompt_eval_count")
        comp_tok = raw.get("eval_count")
        total_tok = (
            prompt_tok + comp_tok
            if isinstance(prompt_tok, int) and isinstance(comp_tok, int)
            else None
        )
        usage = LlmUsage(
            prompt_tokens=prompt_tok if isinstance(prompt_tok, int) else None,
            completion_tokens=comp_tok if isinstance(comp_tok, int) else None,
            total_tokens=total_tok,
        )
        finish = normalize_finish_reason(raw.get("done_reason") or ("stop" if raw.get("done") else None))
        parsed_json = validate_structured_json(content, schema=schema)
        return LlmResponse(
            provider_code="ollama",
            model=str(raw.get("model") or model),
            content_text=content,
            parsed_json=parsed_json,
            usage=usage,
            finish_reason=finish,
            cloud_egress_used=False,
            egress_scrubbed=False,
            latency_ms=latency_ms,
        )
