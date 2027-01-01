"""Pydantic request and response schemas for FIFO Tax Lots & Capital Gains APIs."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from app.accounting.schemas.common import StrictDecimal, StrictRequestModel


class Sec112AEvidenceInput(StrictRequestModel):
    eligible: bool
    fmv_2018_01_31_base: StrictDecimal | None = Field(default=None, ge=0)
    provenance_note: str = Field(min_length=1, max_length=500)
    evidence_source: str = Field(default="manual_confirmation", min_length=1, max_length=64)


class RebuildTaxLotsRequest(StrictRequestModel):
    tax_rule_version: str = Field(default="in_2025_v1", min_length=1, max_length=32)
    trigger_reason: str = Field(default="manual_rebuild", min_length=1, max_length=64)
    sec_112a_evidence: dict[UUID, Sec112AEvidenceInput] | None = None


class TaxLotRebuildOutput(BaseModel):
    rebuild_run_id: UUID
    portfolio_id: UUID
    tax_rule_version: str
    jurisdiction: str
    lot_count: int
    disposal_count: int
    open_lot_count: int
    computed_at: datetime
    sec_112a_provenance: list[dict[str, Any]]
    ca_review_flags: list[dict[str, Any]]
    disclaimer: str
    data_category: str = "derived_projection"


class TaxLotRebuildRunOutput(BaseModel):
    id: UUID
    portfolio_id: UUID
    tax_rule_version: str
    jurisdiction: str
    trigger_reason: str
    status: str
    lot_count: int
    disposal_count: int
    computed_at: datetime
    notes_metadata: dict[str, Any]
    data_category: str = "derived_projection"


class TaxLotOutput(BaseModel):
    id: UUID
    portfolio_id: UUID
    account_id: UUID
    folio_key: str
    instrument_id: UUID
    opening_txn_id: UUID | None
    source_ca_app_id: UUID | None
    rebuild_run_id: UUID
    lot_origin: str
    acquired_date: date
    holding_period_start_date: date
    original_qty: str
    remaining_qty: str
    unit_cost_native: str
    unit_cost_base: str
    fmv_2018_01_31_base: str | None
    sec_112a_eligible: bool
    sec_112a_provenance: str | None
    tax_rule_version: str
    jurisdiction: str
    is_closed: bool
    computed_at: datetime
    data_category: str = "derived_projection"


class TaxLotDisposalOutput(BaseModel):
    id: UUID
    portfolio_id: UUID
    tax_lot_id: UUID
    disposal_txn_id: UUID | None
    source_ca_app_id: UUID | None
    rebuild_run_id: UUID
    disposed_date: date
    disposed_qty: str
    proceeds_base: str
    cost_basis_base: str
    realized_gain_base: str
    holding_days: int
    term_classification: str
    tax_rule_version: str
    jurisdiction: str
    grandfathering_applied: bool
    computed_at: datetime
    data_category: str = "derived_projection"


class TaxLotSummaryOutput(BaseModel):
    rebuild_run_id: UUID | None
    portfolio_id: UUID
    tax_rule_version: str | None
    computed_at: datetime | None
    stcg_realized_gain_base: str
    ltcg_realized_gain_base: str
    vda_realized_gain_base: str
    unknown_realized_gain_base: str
    total_realized_gain_base: str
    total_proceeds_base: str
    total_cost_basis_base: str
    disposal_count: int
    open_lot_count: int
    open_cost_basis_base: str
    sec_112a_grandfathered_count: int
    ca_review_flags: list[dict[str, Any]]
    disclaimer: str
    data_category: str = "derived_projection"
