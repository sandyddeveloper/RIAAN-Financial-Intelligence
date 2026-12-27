"""HTTP middleware: request ID, DNS-rebinding Host guard, security headers, rate limiting."""

from __future__ import annotations

import logging
import time
import uuid

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from app.config.settings import Settings
from app.core.logging import redact_text, request_id_var
from app.core.rate_limit import rate_limiter
from app.core.responses import ErrorDetail, ErrorResponse
from app.core.security import normalize_host_header

logger = logging.getLogger("riaan.http")

_SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "X-Permitted-Cross-Domain-Policies": "none",
    "Cache-Control": "no-store",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    "X-RIAAN-Mode": "recommendation-only",
}


class RiaanSecurityMiddleware(BaseHTTPMiddleware):
    """Unified lightweight middleware keeping per-request overhead minimal."""

    def __init__(self, app, settings: Settings) -> None:
        super().__init__(app)
        self._settings = settings
        self._allowed_hosts = frozenset(settings.allowed_hosts_list)

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        req_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        if len(req_id) > 64 or not req_id.replace("-", "").replace("_", "").isalnum():
            req_id = uuid.uuid4().hex
        token = request_id_var.set(req_id)
        start = time.perf_counter()

        try:
            # 1. DNS-rebinding Host header protection
            host_header = normalize_host_header(request.headers.get("host", ""))
            if host_header and host_header not in self._allowed_hosts:
                return self._error_json(
                    status_code=400,
                    code="INVALID_HOST",
                    message="Host header is not permitted.",
                    req_id=req_id,
                )

            # 2. Rate limiting (skip liveness endpoint)
            path = request.url.path
            if self._settings.rate_limit_enabled and not path.endswith("/health"):
                client_ip = request.client.host if request.client else "unknown"
                normalized_path = path.rstrip("/")
                is_auth_route = any(
                    normalized_path.endswith(seg)
                    for seg in (
                        "/auth/login",
                        "/auth/bootstrap",
                        "/auth/refresh",
                        "/auth/logout",
                        "/auth/native/login",
                        "/auth/native/bootstrap",
                        "/auth/native/refresh",
                        "/auth/native/logout",
                    )
                )
                limit = (
                    self._settings.auth_rate_limit_per_minute
                    if is_auth_route
                    else self._settings.api_rate_limit_per_minute
                )
                bucket = f"{'auth' if is_auth_route else 'api'}:{client_ip}"
                allowed, _remaining = rate_limiter.allow(bucket, limit=limit, window_seconds=60)
                if not allowed:
                    return self._error_json(
                        status_code=429,
                        code="RATE_LIMIT_EXCEEDED",
                        message="Too many requests. Please retry shortly.",
                        req_id=req_id,
                        headers={"Retry-After": "60"},
                    )

            response = await call_next(request)
            elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
            for k, v in _SECURITY_HEADERS.items():
                response.headers.setdefault(k, v)
            response.headers["X-Request-ID"] = req_id
            logger.info(
                "%s %s -> %s (%.2fms)",
                request.method,
                redact_text(path),
                response.status_code,
                elapsed_ms,
            )
            return response
        finally:
            request_id_var.reset(token)

    @staticmethod
    def _error_json(
        *,
        status_code: int,
        code: str,
        message: str,
        req_id: str,
        headers: dict[str, str] | None = None,
    ) -> JSONResponse:
        body = ErrorResponse(error=ErrorDetail(code=code, message=message))
        resp_headers = {**_SECURITY_HEADERS, "X-Request-ID": req_id}
        if headers:
            resp_headers.update(headers)
        return JSONResponse(status_code=status_code, content=body.model_dump(), headers=resp_headers)
