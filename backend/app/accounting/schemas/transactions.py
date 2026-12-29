"""Pydantic request/response schemas for Transaction preview, posting, reversal, and history."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from app.accounting.schemas.common import StrictDecimal, StrictRequestModel


class JournalLegRequest(StrictRequestModel):
    entry_account_type: str = Field(min_length=2, max_length=24)
    direction: str = Field(min_length=5, max_length=6)
    amount: StrictDecimal
    currency: str = Field(min_length=3, max_length=3)
    fx_rate_to_base: StrictDecimal = Decimal("1")
    base_amount: StrictDecimal | None = None
    base_currency: str | None = Field(default=None, min_length=3, max_length=3)
    instrument_id: UUID | None = None
    quantity: StrictDecimal = Decimal("0")
    unit_price: StrictDecimal | None = None
    capitalized_fee_amount: StrictDecimal = Decimal("0")
    capitalized_fee_base_amount: StrictDecimal = Decimal("0")
    memo: str | None = Field(default=None, max_length=255)


class FeeRequest(StrictRequestModel):
    fee_type: str = Field(min_length=2, max_length=32)
    is_tax: bool = False
    capitalized_in_cost: bool = False
    amount: StrictDecimal
    currency: str = Field(min_length=3, max_length=3)
    journal_entry_line_no: int = Field(ge=1)
    fx_rate_to_base: StrictDecimal = Decimal("1")
    fee_instrument_id: UUID | None = None
    fee_instrument_qty: StrictDecimal | None = None
    notes: str | None = Field(default=None, max_length=255)


class PostTransactionRequest(StrictRequestModel):
    account_id: UUID
    txn_type: str = Field(min_length=2, max_length=24)
    txn_subtype: str | None = Field(default=None, max_length=32)
    trade_date: date
    settlement_date: date | None = None
    settlement_status: str = Field(default="UNCONFIRMED", min_length=4, max_length=20)
    effective_at: datetime
    currency: str = Field(min_length=3, max_length=3)
    fx_rate_to_base: StrictDecimal = Decimal("1")
    gross_amount: StrictDecimal
    net_amount: StrictDecimal
    is_external_cash_flow: bool = False
    source_type: str = Field(default="manual", min_length=2, max_length=24)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    dedup_hash: str | None = Field(default=None, min_length=64, max_length=64)
    external_ref_id: str | None = Field(default=None, max_length=120)
    correlation_id: UUID | None = None
    notes: str | None = Field(default=None, max_length=2000)
    metadata: dict[str, Any] = Field(default_factory=dict)
    legs: list[JournalLegRequest] = Field(min_length=2)
    fees: list[FeeRequest] = Field(default_factory=list)


class ReverseTransactionRequest(StrictRequestModel):
    notes: str = Field(min_length=1, max_length=2000)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    correlation_id: UUID | None = None


class TransactionEntryOutput(BaseModel):
    id: UUID
    line_no: int
    entry_account_type: str
    instrument_id: UUID | None
    direction: str
    quantity: str
    unit_price: str | None
    amount: str
    capitalized_fee_amount: str
    capitalized_fee_base_amount: str
    currency: str
    fx_rate_to_base: str
    base_amount: str
    base_currency: str
    memo: str | None


class TransactionFeeOutput(BaseModel):
    id: UUID
    journal_entry_id: UUID
    reverses_fee_id: UUID | None
    fee_type: str
    is_tax: bool
    capitalized_in_cost: bool
    amount: str
    currency: str
    fx_rate_to_base: str
    base_amount: str
    base_currency: str
    fee_instrument_id: UUID | None
    fee_instrument_qty: str | None
    notes: str | None


class TransactionOutput(BaseModel):
    id: UUID
    portfolio_id: UUID
    account_id: UUID
    txn_type: str
    txn_subtype: str | None
    status: str
    trade_date: date
    settlement_date: date | None
    settlement_status: str
    effective_at: datetime
    sequence_no: int
    currency: str
    fx_rate_to_base: str
    base_currency: str
    gross_amount: str
    total_fees: str
    total_taxes: str
    total_fees_base: str
    total_taxes_base: str
    net_amount: str
    is_external_cash_flow: bool
    source_type: str
    external_ref_id: str | None
    correlation_id: UUID | None
    reverses_txn_id: UUID | None
    is_reversal: bool
    dedup_hash: str
    notes: str | None
    created_at: datetime
    idempotent_replay: bool = False


class TransactionDetailOutput(TransactionOutput):
    entries: list[TransactionEntryOutput]
    fees: list[TransactionFeeOutput]


class PreviewLegOutput(BaseModel):
    line_no: int
    entry_account_type: str
    direction: str
    amount: str
    currency: str
    fx_rate_to_base: str
    base_amount: str
    base_currency: str
    instrument_id: UUID | None
    quantity: str


class TransactionPreviewOutput(BaseModel):
    valid: bool
    portfolio_id: UUID
    account_id: UUID
    txn_type: str
    currency: str
    base_currency: str
    gross_amount: str
    total_fees: str
    total_taxes: str
    total_fees_base: str
    total_taxes_base: str
    net_amount: str
    dedup_hash: str
    already_posted: bool
    existing_transaction_id: UUID | None
    legs: list[PreviewLegOutput]
