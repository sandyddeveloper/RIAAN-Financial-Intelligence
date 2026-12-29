"""Pydantic response schemas for Cash, Positions, Valuations, Imports, and Reconciliation."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel


class CashBalanceOutput(BaseModel):
    id: UUID
    portfolio_id: UUID
    account_id: UUID
    currency: str
    trade_date_balance: str
    settled_balance: str
    unsettled_receivable: str
    unsettled_payable: str
    unsettled_balance: str
    unconfirmed_receivable: str
    unconfirmed_payable: str
    unconfirmed_balance: str
    available_balance: str
    negative_cash_status: str
    as_of_date: date
    last_txn_id: UUID | None
    recomputed_at: datetime
    data_category: str = "derived_projection"


class PositionSnapshotOutput(BaseModel):
    id: UUID
    portfolio_id: UUID
    account_id: UUID
    instrument_id: UUID
    as_of_date: date
    is_latest: bool
    quantity: str
    avg_cost_native: str
    avg_cost_base: str
    cost_basis_native: str
    cost_basis_base: str
    native_currency: str
    base_currency: str
    market_price_native: str | None
    market_value_native: str | None
    market_value_base: str | None
    unrealized_pnl_native: str | None
    unrealized_pnl_base: str | None
    unrealized_fx_pnl_base: str | None
    realized_pnl_cum_base: str
    dividends_cum_base: str
    freshness_status: str
    valuation_status: str
    recomputed_at: datetime
    data_category: str = "derived_projection"


class PortfolioValuationOutput(BaseModel):
    id: UUID
    portfolio_id: UUID
    valuation_date: date
    base_currency: str
    total_market_value: str | None
    valued_market_value: str
    cash_value: str
    total_invested_net: str
    total_cost_basis: str
    unrealized_pnl: str | None
    realized_pnl_cum: str
    dividends_cum: str
    fees_cum: str
    taxes_cum: str
    xirr: str | None
    cagr: str | None
    twr_cumulative: str | None
    mwr_cumulative: str | None
    completeness_status: str
    missing_price_count: int
    stale_price_count: int
    missing_fx_count: int
    warnings: list[Any]
    computed_at: datetime
    data_category: str = "market_valuation"


class ExternalImportOutput(BaseModel):
    id: UUID
    portfolio_id: UUID
    account_id: UUID | None
    source_type: str
    original_filename: str | None
    file_sha256: str
    status: str
    total_rows: int
    valid_rows: int
    duplicate_rows: int
    error_rows: int
    committed_rows: int
    statement_from: date | None
    statement_to: date | None
    committed_at: datetime | None
    created_at: datetime


class ReconciliationRecordOutput(BaseModel):
    id: UUID
    portfolio_id: UUID
    account_id: UUID | None
    import_id: UUID | None
    instrument_id: UUID | None
    as_of_date: date
    reconciliation_scope: str
    source_side: str
    ledger_value: str | None
    external_value: str | None
    difference: str | None
    tolerance_used: str
    unit_or_currency: str | None
    status: str
    resolution_txn_id: UUID | None
    resolution_notes: str | None
    resolved_at: datetime | None
