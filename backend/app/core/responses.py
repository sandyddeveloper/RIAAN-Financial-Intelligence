"""Standardised API response envelopes for RIAAN Wealth."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

from app.core.logging import request_id_var

T = TypeVar("T")


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ResponseMeta(BaseModel):
    """Metadata attached to every API response."""

    timestamp: str = Field(default_factory=_now_utc_iso)
    request_id: str | None = Field(default_factory=lambda: request_id_var.get())
    read_only: bool = True


class PaginationMeta(BaseModel):
    """Pagination descriptor for list endpoints."""

    total: int
    limit: int
    offset: int


class ApiResponse(BaseModel, Generic[T]):
    """Success envelope returned by all /api/v1 endpoints."""

    success: bool = True
    data: T
    meta: ResponseMeta = Field(default_factory=ResponseMeta)
    pagination: PaginationMeta | None = None


class ErrorDetail(BaseModel):
    """Structured error payload (never leaks secrets or stack traces)."""

    code: str
    message: str
    details: Any | None = None


class ErrorResponse(BaseModel):
    """Error envelope returned by all centralised exception handlers."""

    success: bool = False
    error: ErrorDetail
    meta: ResponseMeta = Field(default_factory=ResponseMeta)


def ok(data: T, *, pagination: PaginationMeta | None = None) -> ApiResponse[T]:
    """Wrap payload in standard ApiResponse."""
    return ApiResponse(data=data, pagination=pagination)
