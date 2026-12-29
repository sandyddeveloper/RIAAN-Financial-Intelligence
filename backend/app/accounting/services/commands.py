"""Typed commands and immutable DTO results for accounting services."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID


@dataclass(frozen=True)
class JournalLegInput:
    """Validated input specification for a single double-entry journal leg."""

    entry_account_type: str
    direction: str
    amount: Decimal | int | str
    currency: str
    fx_rate_to_base: Decimal | int | str = Decimal("1")
    base_amount: Decimal | int | str | None = None
    base_currency: str | None = None
    instrument_id: UUID | None = None
    quantity: Decimal | int | str = Decimal("0")
    unit_price: Decimal | int | str | None = None
    capitalized_fee_amount: Decimal | int | str = Decimal("0")
    capitalized_fee_base_amount: Decimal | int | str = Decimal("0")
    memo: str | None = None


@dataclass(frozen=True)
class FeeInput:
    """Validated input specification for an itemized fee/tax/gas record."""

    fee_type: str
    is_tax: bool
    capitalized_in_cost: bool
    amount: Decimal | int | str
    currency: str
    journal_entry_line_no: int
    fx_rate_to_base: Decimal | int | str = Decimal("1")
    fee_instrument_id: UUID | None = None
    fee_instrument_qty: Decimal | int | str | None = None
    notes: str | None = None


@dataclass(frozen=True)
class PostTransactionCommand:
    """Command to atomically validate and post a balanced accounting transaction."""

    user_id: UUID
    portfolio_id: UUID
    account_id: UUID
    txn_type: str
    trade_date: date
    effective_at: datetime
    currency: str
    gross_amount: Decimal | int | str
    net_amount: Decimal | int | str
    source_type: str
    legs: tuple[JournalLegInput, ...]
    fees: tuple[FeeInput, ...] = ()
    txn_subtype: str | None = None
    settlement_date: date | None = None
    settlement_status: str = "UNCONFIRMED"
    fx_rate_to_base: Decimal | int | str = Decimal("1")
    is_external_cash_flow: bool = False
    idempotency_key: str | None = None
    dedup_hash: str | None = None
    import_id: UUID | None = None
    import_record_id: UUID | None = None
    corporate_action_id: UUID | None = None
    corporate_action_application_id: UUID | None = None
    external_ref_id: str | None = None
    correlation_id: UUID | None = None
    notes: str | None = None
    metadata_json: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReverseTransactionCommand:
    """Command to atomically reverse an existing immutable posted transaction."""

    user_id: UUID
    portfolio_id: UUID
    transaction_id: UUID
    notes: str
    idempotency_key: str | None = None
    correlation_id: UUID | None = None


@dataclass(frozen=True)
class PostedTransactionResult:
    """Immutable DTO returned by posting and reversal services (never raw ORM)."""

    transaction_id: UUID
    portfolio_id: UUID
    account_id: UUID
    txn_type: str
    sequence_no: int
    currency: str
    base_currency: str
    gross_amount: Decimal
    total_fees: Decimal
    total_taxes: Decimal
    total_fees_base: Decimal
    total_taxes_base: Decimal
    net_amount: Decimal
    dedup_hash: str
    settlement_status: str
    settlement_date: date | None
    is_reversal: bool
    reverses_txn_id: UUID | None
    idempotent_replay: bool = False
