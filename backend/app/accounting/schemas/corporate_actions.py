"""Strict Pydantic schemas for Corporate Action events and per-account applications."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from app.accounting.schemas.common import StrictDecimal, StrictRequestModel
from app.accounting.types import CorporateActionEventStatus, CorporateActionType


class CreateCorporateActionRequest(StrictRequestModel):
    instrument_id: UUID
    target_instrument_id: UUID | None = None
    action_type: CorporateActionType
    announcement_date: date | None = None
    ex_date: date
    record_date: date | None = None
    allotment_date: date | None = None
    pay_date: date | None = None
    ratio_numerator: StrictDecimal | None = None
    ratio_denominator: StrictDecimal | None = None
    cost_allocation_ratio: StrictDecimal | None = None
    cash_per_unit: StrictDecimal | None = None
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    issue_price_per_unit: StrictDecimal | None = None
    cash_in_lieu_policy: str = Field(default="book_cash", min_length=4, max_length=24)
    source_type: str = Field(default="manual", min_length=2, max_length=24)
    external_event_key: str = Field(min_length=1, max_length=120)
    event_status: CorporateActionEventStatus = CorporateActionEventStatus.ANNOUNCED
    notes: str | None = Field(default=None, max_length=2000)
    metadata: dict[str, Any] = Field(default_factory=dict)


class AmendCorporateActionRequest(StrictRequestModel):
    target_instrument_id: UUID | None = None
    announcement_date: date | None = None
    ex_date: date | None = None
    record_date: date | None = None
    allotment_date: date | None = None
    pay_date: date | None = None
    ratio_numerator: StrictDecimal | None = None
    ratio_denominator: StrictDecimal | None = None
    cost_allocation_ratio: StrictDecimal | None = None
    cash_per_unit: StrictDecimal | None = None
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    issue_price_per_unit: StrictDecimal | None = None
    cash_in_lieu_policy: str | None = Field(default=None, min_length=4, max_length=24)
    event_status: CorporateActionEventStatus | None = None
    notes: str | None = Field(default=None, max_length=2000)


class SupersedeCorporateActionRequest(StrictRequestModel):
    replacement: CreateCorporateActionRequest


class PreviewCorporateActionRequest(StrictRequestModel):
    account_id: UUID
    tax_withheld: StrictDecimal = Decimal("0")
    reinvestment_price: StrictDecimal | None = None
    subscribed_quantity: StrictDecimal | None = None
    new_identifier_type: str | None = Field(default=None, min_length=2, max_length=24)
    new_identifier_value: str | None = Field(default=None, min_length=1, max_length=80)


class ApproveCorporateActionRequest(StrictRequestModel):
    preview_sha256: str = Field(min_length=64, max_length=64)


class ApplyCorporateActionRequest(StrictRequestModel):
    preview_sha256: str = Field(min_length=64, max_length=64)
    tax_withheld: StrictDecimal = Decimal("0")
    reinvestment_price: StrictDecimal | None = None
    subscribed_quantity: StrictDecimal | None = None
    new_identifier_type: str | None = Field(default=None, min_length=2, max_length=24)
    new_identifier_value: str | None = Field(default=None, min_length=1, max_length=80)


class ReverseCorporateActionRequest(StrictRequestModel):
    notes: str = Field(min_length=1, max_length=2000)


class CorporateActionOutput(BaseModel):
    id: UUID
    instrument_id: UUID
    target_instrument_id: UUID | None
    action_type: str
    announcement_date: date | None
    ex_date: date
    record_date: date | None
    allotment_date: date | None
    pay_date: date | None
    ratio_numerator: str | None
    ratio_denominator: str | None
    cost_allocation_ratio: str | None
    cash_per_unit: str | None
    currency: str | None
    issue_price_per_unit: str | None
    cash_in_lieu_policy: str
    source_type: str
    external_event_key: str
    event_status: str
    event_version: int
    notes: str | None
    created_at: datetime
    updated_at: datetime


class CorporateActionApplicationOutput(BaseModel):
    id: UUID
    corporate_action_id: UUID
    portfolio_id: UUID
    account_id: UUID
    application_seq: int
    idempotency_key: str
    application_status: str
    eligible_quantity: str | None
    calculated_new_qty: str | None
    fractional_qty_residual: str | None
    cash_in_lieu_expected: str | None
    duplicate_check_status: str
    matched_external_txn_id: UUID | None
    preview_sha256: str | None
    corporate_action_event_version: int | None
    corporate_action_updated_at: datetime | None
    approved_by_user_id: UUID | None
    approved_at: datetime | None
    applied_at: datetime | None
    attempt_count: int
    last_error_summary: str | None
    reversal_correlation_id: UUID | None
    reversal_txn_id: UUID | None
    reversed_at: datetime | None
    generated_transaction_ids: list[UUID] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
