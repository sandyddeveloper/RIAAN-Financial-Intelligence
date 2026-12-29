"""Pydantic request/response schemas for Portfolio endpoints."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.accounting.schemas.common import StrictRequestModel
from app.accounting.types import CostBasisMethod


class CreatePortfolioRequest(StrictRequestModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=1000)
    base_currency: str = Field(default="INR", min_length=3, max_length=3)
    cost_basis_method: CostBasisMethod = CostBasisMethod.WEIGHTED_AVERAGE
    tax_basis_method: CostBasisMethod = CostBasisMethod.FIFO
    is_default: bool = False


class UpdatePortfolioRequest(StrictRequestModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=1000)
    is_default: bool | None = None
    is_active: bool | None = None


class PortfolioOutput(BaseModel):
    id: UUID
    name: str
    description: str | None
    base_currency: str
    cost_basis_method: str
    tax_basis_method: str
    is_default: bool
    is_active: bool
    created_at: datetime
    updated_at: datetime
