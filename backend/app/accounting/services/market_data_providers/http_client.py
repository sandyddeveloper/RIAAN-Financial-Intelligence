"""SSRF-hardened HTTPS client for market data providers (Phase A2.2)."""

from __future__ import annotations

import ipaddress
import re
import socket
import ssl
from collections.abc import Callable
from typing import Any
from urllib.parse import SplitResult, urlsplit, urlunsplit

import httpx

from app.accounting.services.market_data_providers.errors import (
    ProviderAuthError,
    ProviderDataValidationError,
    ProviderRateLimitError,
    ProviderResourceNotFoundError,
    ProviderSsrfBlockedError,
    ProviderTransientError,
)

_SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:api_key|apikey|token|access_token|key|secret|password)=)([^&]+)",
    re.IGNORECASE,
)


def redact_url_secrets(url: str) -> str:
    """Redact sensitive query parameters from a URL before logging or error reporting."""
    return _SENSITIVE_QUERY_RE.sub(r"\1[REDACTED]", url)


def validate_resolved_ip(ip_str: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Validate that a resolved IP is globally routable (rejects private/loopback/metadata/multicast)."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError as exc:
        raise ProviderSsrfBlockedError(f"Invalid IP address resolved: {ip_str!r}") from exc

    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or not addr.is_global
    ):
        raise ProviderSsrfBlockedError(
            f"Blocked non-public destination IP {ip_str!r}."
        )
    return addr


def validate_outbound_https_url(
    url: str, *, allowed_hosts: frozenset[str]
) -> tuple[SplitResult, str, int]:
    """Validate URL scheme, credentials-free authority, and static HTTPS host allowlist."""
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise ProviderSsrfBlockedError(
            f"Only HTTPS outbound URLs are permitted (got {parsed.scheme!r})."
        )
    if parsed.username or parsed.password:
        raise ProviderSsrfBlockedError("URLs containing embedded credentials are prohibited.")
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ProviderSsrfBlockedError("Outbound URL missing hostname.")
    if hostname not in allowed_hosts:
        raise ProviderSsrfBlockedError(
            f"Host {hostname!r} is not in the provider HTTPS allowlist."
        )
    port = parsed.port or 443
    return parsed, hostname, port


def _resolve_and_pin_ip(
    hostname: str,
    port: int,
    *,
    resolver: Callable[..., list[Any]] = socket.getaddrinfo,
) -> str:
    try:
        infos = resolver(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ProviderTransientError(
            f"DNS resolution failed for {hostname!r}.",
            failure_category="DNS_RESOLUTION_FAILED",
        ) from exc

    if not infos:
        raise ProviderTransientError(
            f"DNS resolution returned no addresses for {hostname!r}.",
            failure_category="DNS_RESOLUTION_FAILED",
        )

    validated_ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        validate_resolved_ip(raw_ip)
        validated_ips.append(raw_ip)

    if not validated_ips:
        raise ProviderSsrfBlockedError(f"No valid public IP resolved for {hostname!r}.")
    return validated_ips[0]


def _is_tls_error(exc: BaseException) -> bool:
    """Return True if a transport exception or its cause chain represents a TLS/SSL failure."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLError):
            return True
        msg = str(cur).lower()
        if "ssl" in msg or "tls" in msg or "certificate" in msg:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _parse_retry_after(headers: httpx.Headers) -> float | None:
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        val = float(raw.strip())
        return max(0.0, val)
    except ValueError:
        return None


class SecureProviderHttpClient:
    """SSRF-hardened async HTTPS client with IP pinning, SNI preservation, and secret redaction."""

    def __init__(
        self,
        *,
        allowed_hosts: frozenset[str],
        connect_timeout: float = 5.0,
        read_timeout: float = 10.0,
        total_timeout: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
        dns_resolver: Callable[..., list[Any]] = socket.getaddrinfo,
    ) -> None:
        if not allowed_hosts:
            raise ValueError("allowed_hosts must be non-empty.")
        self._allowed_hosts = frozenset(h.strip().lower() for h in allowed_hosts)
        self._timeout = httpx.Timeout(
            timeout=total_timeout,
            connect=connect_timeout,
            read=read_timeout,
            write=read_timeout,
            pool=connect_timeout,
        )
        self._transport = transport
        self._dns_resolver = dns_resolver

    async def get_json(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> Any:
        resp = await self.request("GET", url, headers=headers, params=params)
        return resp.json()

    async def post_json(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        content: bytes | None = None,
        json_body: Any | None = None,
        max_response_bytes: int = 1_048_576,
    ) -> Any:
        resp = await self.request(
            "POST",
            url,
            headers=headers,
            params=params,
            content=content,
            json_body=json_body,
            max_response_bytes=max_response_bytes,
        )
        return resp.json()

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        content: bytes | None = None,
        json_body: Any | None = None,
        max_response_bytes: int | None = None,
    ) -> httpx.Response:
        parsed, hostname, port = validate_outbound_https_url(
            url, allowed_hosts=self._allowed_hosts
        )
        pinned_ip = _resolve_and_pin_ip(hostname, port, resolver=self._dns_resolver)

        # Pin the validated IP in the connection target while preserving Host + TLS SNI.
        ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
        pinned_netloc = f"{ip_host}:{port}" if parsed.port else ip_host
        pinned_url = urlunsplit(
            (parsed.scheme, pinned_netloc, parsed.path, parsed.query, "")
        )

        req_headers = dict(headers or {})
        req_headers["Host"] = parsed.netloc
        if content is not None:
            req_headers.setdefault("Content-Type", "application/json")

        client_kwargs: dict[str, Any] = {
            "timeout": self._timeout,
            "follow_redirects": False,
            "trust_env": False,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        req_kwargs: dict[str, Any] = {
            "headers": req_headers,
            "params": params,
            "extensions": {"sni_hostname": hostname},
        }
        if content is not None:
            req_kwargs["content"] = content
        elif json_body is not None:
            req_kwargs["json"] = json_body

        safe_url = redact_url_secrets(url)
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                if max_response_bytes is None:
                    response = await client.request(method, pinned_url, **req_kwargs)
                else:
                    async with client.stream(method, pinned_url, **req_kwargs) as stream_resp:
                        if stream_resp.status_code >= 300:
                            response = httpx.Response(
                                status_code=stream_resp.status_code,
                                headers=stream_resp.headers,
                                content=b"",
                                request=stream_resp.request,
                            )
                        else:
                            buf = bytearray()
                            async for chunk in stream_resp.aiter_bytes():
                                buf.extend(chunk)
                                if len(buf) > max_response_bytes:
                                    raise ProviderDataValidationError(
                                        f"Provider response exceeded max_response_bytes ({max_response_bytes}) for {safe_url}."
                                    )
                            response = httpx.Response(
                                status_code=stream_resp.status_code,
                                headers=stream_resp.headers,
                                content=bytes(buf),
                                request=stream_resp.request,
                            )
        except httpx.TimeoutException as exc:
            raise ProviderTransientError(
                f"Provider request timed out for {safe_url}.",
                failure_category="HTTP_TIMEOUT",
            ) from exc
        except httpx.TransportError as exc:
            if _is_tls_error(exc):
                raise ProviderTransientError(
                    f"Provider TLS/certificate error for {safe_url}: {type(exc).__name__}",
                    failure_category="TLS_HANDSHAKE_FAILED",
                ) from exc
            raise ProviderTransientError(
                f"Provider transport error for {safe_url}: {type(exc).__name__}",
                failure_category="HTTP_TRANSPORT_ERROR",
            ) from exc

        if 300 <= response.status_code < 400:
            raise ProviderSsrfBlockedError(
                f"Provider HTTP redirect ({response.status_code}) blocked for {safe_url}."
            )
        if response.status_code in (401, 403):
            raise ProviderAuthError(
                f"Provider authentication rejected ({response.status_code}) for {safe_url}.",
                status_code=response.status_code,
            )
        if response.status_code == 404:
            raise ProviderResourceNotFoundError(
                f"Provider resource not found (404) for {safe_url}."
            )
        if response.status_code == 408:
            raise ProviderTransientError(
                f"Provider request timeout (408) for {safe_url}.",
                status_code=408,
                failure_category="HTTP_408",
            )
        if response.status_code == 429:
            raise ProviderRateLimitError(
                f"Provider rate limit (429) for {safe_url}.",
                retry_after_seconds=_parse_retry_after(response.headers),
                is_remote_429=True,
            )
        if response.status_code >= 500:
            raise ProviderTransientError(
                f"Provider server error ({response.status_code}) for {safe_url}.",
                status_code=response.status_code,
                failure_category="HTTP_5XX",
            )
        if response.status_code >= 400:
            raise ProviderDataValidationError(
                f"Permanent provider client error ({response.status_code}) for {safe_url}."
            )
        return response
