"""Pydantic request/response schemas for Account and Instrument endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from app.accounting.schemas.common import StrictRequestModel


class CreateAccountRequest(StrictRequestModel):
    account_type: str = Field(min_length=2, max_length=32)
    institution_name: str = Field(min_length=1, max_length=100)
    label: str = Field(min_length=1, max_length=100)
    base_currency: str = Field(default="INR", min_length=3, max_length=3)
    broker_connection_id: UUID | None = None
    external_ref: str | None = Field(default=None, max_length=120)
    metadata: dict[str, Any] = Field(default_factory=dict)


class AccountOutput(BaseModel):
    id: UUID
    portfolio_id: UUID
    broker_connection_id: UUID | None
    account_type: str
    institution_name: str
    label: str
    external_ref_masked: str | None
    base_currency: str
    is_active: bool
    metadata: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class InstrumentOutput(BaseModel):
    id: UUID
    category_id: UUID
    canonical_symbol: str
    name: str
    exchange_code: str
    currency: str
    country_code: str | None
    sector: str | None
    allows_fractional: bool
    quantity_scale: int
    valuation_basis: str
    is_active: bool
