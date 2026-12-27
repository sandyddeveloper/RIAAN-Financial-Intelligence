"""Domain exceptions and centralised FastAPI exception handlers."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.core.logging import redact_data, redact_text
from app.core.responses import ErrorDetail, ErrorResponse

logger = logging.getLogger(__name__)


class RiaanError(Exception):
    """Base domain exception mapped to a consistent HTTP error envelope."""

    status_code: int = status.HTTP_500_INTERNAL_SERVER_ERROR
    error_code: str = "INTERNAL_ERROR"

    def __init__(self, message: str, *, details: Any | None = None, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details
        if status_code is not None:
            self.status_code = status_code


class AuthenticationError(RiaanError):
    status_code = status.HTTP_401_UNAUTHORIZED
    error_code = "AUTHENTICATION_FAILED"


class AuthorizationError(RiaanError):
    status_code = status.HTTP_403_FORBIDDEN
    error_code = "FORBIDDEN"


class ForbiddenFinancialOperationError(RiaanError):
    status_code = status.HTTP_403_FORBIDDEN
    error_code = "READ_ONLY_POLICY_VIOLATION"


class NotFoundError(RiaanError):
    status_code = status.HTTP_404_NOT_FOUND
    error_code = "NOT_FOUND"


class ConflictError(RiaanError):
    status_code = status.HTTP_409_CONFLICT
    error_code = "CONFLICT"


class ValidationDomainError(RiaanError):
    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    error_code = "VALIDATION_ERROR"


class RateLimitExceededError(RiaanError):
    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    error_code = "RATE_LIMIT_EXCEEDED"


class AuditIntegrityError(RiaanError):
    status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
    error_code = "AUDIT_INTEGRITY_ERROR"


def _build_error_response(
    status_code: int,
    code: str,
    message: str,
    details: Any | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body = ErrorResponse(
        error=ErrorDetail(
            code=code,
            message=redact_text(message),
            details=redact_data(details) if details is not None else None,
        )
    )
    return JSONResponse(status_code=status_code, content=body.model_dump(), headers=headers)


def register_exception_handlers(app: FastAPI) -> None:
    """Attach centralised exception handlers so every error shares one contract."""

    @app.exception_handler(RiaanError)
    async def handle_domain_error(_request: Request, exc: RiaanError) -> JSONResponse:
        headers = {"Retry-After": "60"} if isinstance(exc, RateLimitExceededError) else None
        return _build_error_response(exc.status_code, exc.error_code, exc.message, exc.details, headers=headers)

    @app.exception_handler(HTTPException)
    async def handle_http_exception(_request: Request, exc: HTTPException) -> JSONResponse:
        code = f"HTTP_{exc.status_code}"
        msg = exc.detail if isinstance(exc.detail, str) else "Request failed"
        return _build_error_response(exc.status_code, code, msg, headers=dict(exc.headers or {}) or None)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        sanitized_errors = [
            {"loc": list(err.get("loc", ())), "msg": err.get("msg", "Invalid value"), "type": err.get("type", "")}
            for err in exc.errors()
        ]
        return _build_error_response(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "VALIDATION_ERROR",
            "Request validation failed.",
            details=sanitized_errors,
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled server exception: %s", type(exc).__name__)
        return _build_error_response(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "INTERNAL_ERROR",
            "An unexpected internal error occurred.",
        )
