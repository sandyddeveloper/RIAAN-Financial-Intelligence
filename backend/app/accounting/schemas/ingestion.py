"""Pydantic schemas for Stage 1 Data Providers, Broker Connections, and Staged Imports."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.accounting.schemas.common import StrictDecimal, StrictRequestModel


class DataProviderOutput(BaseModel):
    id: UUID
    code: str
    name: str
    category: str
    base_url: str | None
    requires_auth: bool
    is_read_only: bool
    is_enabled: bool
    rate_limit_rpm: int
    circuit_state: str
    cooldown_until: datetime | None
    last_success_at: datetime | None
    notes: str | None


class BrokerConnectionOutput(BaseModel):
    id: UUID
    broker_code: str
    label: str
    access_mode: str
    capabilities: list[str]
    secret_ref_masked: str | None
    status: str
    last_synced_at: datetime | None
    metadata_json: dict[str, Any]


class ExternalImportStageOutput(BaseModel):
    id: UUID
    portfolio_id: UUID
    account_id: UUID | None
    source_type: str
    original_filename: str | None
    file_sha256: str
    file_size_bytes: int
    mime_type: str | None
    statement_from: date | None
    statement_to: date | None
    parser_version: str
    status: str
    total_rows: int
    valid_rows: int
    duplicate_rows: int
    error_rows: int
    committed_rows: int
    error_summary: str | None
    created_at: datetime
    idempotent_replay: bool = False


class OrphanCleanupOutput(BaseModel):
    removed_files: int


class ImportRecordOutput(BaseModel):
    id: UUID
    import_id: UUID
    portfolio_id: UUID
    row_number: int
    record_kind: str
    status: str
    candidate_dedup_hash: str | None
    posted_txn_id: UUID | None
    normalized_json: dict[str, Any] | None
    validation_errors_json: list[Any]
    created_at: datetime


class DuplicateDecisionItem(StrictRequestModel):
    import_record_id: UUID
    action: Literal["commit", "skip"]
    reason: str = Field(..., min_length=3, max_length=500)


class CommitImportRequest(StrictRequestModel):
    decisions: list[DuplicateDecisionItem] = Field(default_factory=list, max_length=5000)


class ReconciliationItemRequest(StrictRequestModel):
    reconciliation_scope: Literal[
        "HOLDING_QTY",
        "COST_BASIS",
        "CASH_BALANCE",
        "MISSING_IN_LEDGER",
        "MISSING_IN_EXTERNAL",
        "FOLIO_MISMATCH",
    ]
    source_side: Literal[
        "broker_statement",
        "cas_cams",
        "cas_kfintech",
        "cas_nsdl_cdsl",
        "manual_check",
    ]
    statement_date: date
    external_value: StrictDecimal | None = None
    account_id: UUID | None = None
    import_id: UUID | None = None
    instrument_id: UUID | None = None
    external_position_key: str | None = Field(default=None, max_length=128)
    unit_or_currency: str | None = Field(default=None, max_length=16)
    cash_basis: Literal["trade_date", "settled"] = "trade_date"
    external_cost_basis_method: Literal["WAC", "FIFO", "SPECIFIC_ID"] | None = None


class RunReconciliationRequest(StrictRequestModel):
    items: list[ReconciliationItemRequest] = Field(..., min_length=1, max_length=500)
    tolerance_policy_version: Literal["v1"] = "v1"


class ResolveReconciliationRequest(StrictRequestModel):
    resolution_status: Literal[
        "ACCEPTED_VARIANCE", "RESOLVED_BY_IMPORT", "RESOLVED_BY_ADJUSTMENT"
    ]
    resolution_notes: str | None = Field(default=None, max_length=1000)
    resolution_txn_id: UUID | None = None
    adjustment_account_id: UUID | None = None
    adjustment_amount: StrictDecimal | None = None
    adjustment_currency: str | None = Field(default=None, max_length=3)
    adjustment_direction: Literal["INCREASE", "DECREASE"] = "INCREASE"


class ReconciliationRunRecordOutput(BaseModel):
    id: UUID
    run_id: UUID
    portfolio_id: UUID
    account_id: UUID | None
    import_id: UUID | None
    instrument_id: UUID | None
    statement_date: date
    as_of_date: date
    reconciliation_scope: str
    source_side: str
    tolerance_policy_version: str
    external_position_key: str | None
    run_key_sha256: str
    is_legacy_backfill: bool
    ledger_value: str | None
    external_value: str | None
    difference: str | None
    tolerance_used: str
    unit_or_currency: str | None
    status: str
    resolution_txn_id: UUID | None
    resolution_notes: str | None
    resolved_at: datetime | None
    methodology_difference: str | None = None
    fx_status: str | None = None
    folio_verification_status: str | None = None


class ReconcileCasImportRequest(StrictRequestModel):
    tolerance_policy_version: Literal["v1"] = "v1"
    include_cost_basis: bool = False
    folio_account_map: dict[str, UUID] = Field(default_factory=dict, max_length=500)


class CasReconciliationRunOutput(BaseModel):
    run_id: UUID
    import_id: UUID
    source_type: str
    statement_date: date
    tolerance_policy_version: str
    mapping_fingerprint: str
    created_count: int
    reused_count: int
    preserved_resolved_count: int
    counts_by_scope: dict[str, int]
    counts_by_status: dict[str, int]
    records: list[ReconciliationRunRecordOutput]
