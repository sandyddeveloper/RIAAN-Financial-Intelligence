"""Pydantic schemas for Stage 1 Data Providers, Broker Connections, and Staged Imports."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel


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
