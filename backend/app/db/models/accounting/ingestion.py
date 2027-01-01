"""Staged ingestion & 3-way reconciliation ORM models (3 tables).

Matches docs/architecture/accounting/ACCOUNTING_DATABASE_SCHEMA.md §3.17-§3.19 (Rev 4).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UtcTimestampMixin


class ExternalImport(Base, UtcTimestampMixin):
    """Batch metadata for uploaded/fetched broker statements, CAS PDFs, and CSV/Excel files."""

    __tablename__ = "external_imports"
    __table_args__ = (
        UniqueConstraint("user_id", "file_sha256", name="user_file_sha256"),
        UniqueConstraint("id", "user_id", "portfolio_id", name="id_user_portfolio"),
        ForeignKeyConstraint(
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_external_imports_portfolio_owner",
        ),
        ForeignKeyConstraint(
            ["account_id", "user_id", "portfolio_id"],
            ["accounts.id", "accounts.user_id", "accounts.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_external_imports_account_owner",
        ),
        CheckConstraint(
            "source_type IN ("
            "'groww_csv', 'groww_xlsx', 'groww_pdf', 'cas_cams', 'cas_kfintech', "
            "'cas_nsdl_cdsl', 'generic_csv', 'generic_xlsx', 'broker_sync', 'manual_nav')",
            name="valid_source_type",
        ),
        CheckConstraint(
            "status IN ("
            "'UPLOADED', 'PARSED', 'VALIDATED', 'PREVIEWED', 'COMMITTED', "
            "'PARTIALLY_FAILED', 'FAILED', 'CANCELLED')",
            name="valid_import_status",
        ),
        CheckConstraint("file_size_bytes >= 0", name="non_negative_size"),
        CheckConstraint("char_length(file_sha256) = 64", name="file_sha256_len"),
        CheckConstraint(
            "statement_to IS NULL OR statement_from IS NULL OR statement_to >= statement_from",
            name="valid_statement_period",
        ),
        Index(
            "ix_external_imports_user_status",
            "user_id",
            "status",
            text("created_at DESC"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    portfolio_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    account_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    broker_connection_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("broker_connections.id", ondelete="SET NULL"),
        nullable=True,
    )
    provider_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("data_providers.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_type: Mapped[str] = mapped_column(String(24), nullable=False)
    original_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    mime_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    vault_path_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    statement_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    statement_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    parser_version: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    total_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    valid_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duplicate_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    committed_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    committed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ImportRecord(Base, UtcTimestampMixin):
    """Row-level encrypted staging record inside an ``ExternalImport`` batch."""

    __tablename__ = "import_records"
    __table_args__ = (
        UniqueConstraint("import_id", "row_number", name="import_row_number"),
        UniqueConstraint("id", "import_id", "user_id", "portfolio_id", name="id_imp_user_port"),
        ForeignKeyConstraint(
            ["import_id", "user_id", "portfolio_id"],
            ["external_imports.id", "external_imports.user_id", "external_imports.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_import_records_import_owner",
        ),
        ForeignKeyConstraint(
            ["posted_txn_id", "user_id", "portfolio_id"],
            ["transactions.id", "transactions.user_id", "transactions.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_import_records_posted_txn_owner",
        ),
        CheckConstraint("row_number >= 1", name="positive_row_number"),
        CheckConstraint(
            "record_kind IN ("
            "'transaction', 'holding_snapshot', 'cash_balance', "
            "'corporate_action', 'dividend', 'unknown')",
            name="valid_record_kind",
        ),
        CheckConstraint(
            "status IN ("
            "'STAGED', 'VALID', 'INVALID', 'DUPLICATE_EXACT', "
            "'DUPLICATE_SUSPECTED', 'COMMITTED', 'SKIPPED_BY_USER')",
            name="valid_record_status",
        ),
        Index("ix_import_records_status", "import_id", "status"),
        Index(
            "ix_import_records_dedup",
            "candidate_dedup_hash",
            postgresql_where=text("candidate_dedup_hash IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    import_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    portfolio_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)
    record_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    raw_payload_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    candidate_dedup_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    posted_txn_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    validation_errors_json: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)


class ReconciliationRecord(Base, UtcTimestampMixin):
    """Persistent 3-way reconciliation result (Ledger vs Broker vs RTA/Depository CAS)."""

    __tablename__ = "reconciliation_records"
    __table_args__ = (
        ForeignKeyConstraint(
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_recon_records_portfolio_owner",
        ),
        ForeignKeyConstraint(
            ["account_id", "user_id", "portfolio_id"],
            ["accounts.id", "accounts.user_id", "accounts.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_recon_records_account_owner",
        ),
        ForeignKeyConstraint(
            ["import_id", "user_id", "portfolio_id"],
            ["external_imports.id", "external_imports.user_id", "external_imports.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_recon_records_import_owner",
        ),
        ForeignKeyConstraint(
            ["resolution_txn_id", "user_id", "portfolio_id"],
            ["transactions.id", "transactions.user_id", "transactions.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_recon_records_resolution_txn_owner",
        ),
        CheckConstraint(
            "reconciliation_scope IN ("
            "'HOLDING_QTY', 'COST_BASIS', 'CASH_BALANCE', "
            "'MISSING_IN_LEDGER', 'MISSING_IN_EXTERNAL', 'FOLIO_MISMATCH')",
            name="valid_scope",
        ),
        CheckConstraint(
            "source_side IN ("
            "'broker_statement', 'cas_cams', 'cas_kfintech', 'cas_nsdl_cdsl', 'manual_check')",
            name="valid_source_side",
        ),
        CheckConstraint(
            "status IN ("
            "'MATCHED', 'WITHIN_TOLERANCE', 'DISCREPANCY_OPEN', "
            "'RESOLVED_BY_ADJUSTMENT', 'RESOLVED_BY_IMPORT', 'ACCEPTED_VARIANCE')",
            name="valid_status",
        ),
        CheckConstraint("char_length(run_key_sha256) = 64", name="run_key_sha256_len"),
        UniqueConstraint("portfolio_id", "run_key_sha256", name="portfolio_run_key"),
        Index(
            "ix_recon_open",
            "user_id",
            "portfolio_id",
            "status",
            postgresql_where=text("status = 'DISCREPANCY_OPEN'"),
        ),
        Index(
            "ix_recon_import",
            "import_id",
            postgresql_where=text("import_id IS NOT NULL"),
        ),
        Index("ix_recon_run_id", "run_id"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    portfolio_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    account_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    import_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    instrument_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("financial_instruments.id", ondelete="SET NULL"),
        nullable=True,
    )
    run_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    statement_date: Mapped[date] = mapped_column(Date, nullable=False)
    as_of_date: Mapped[date] = mapped_column(Date, nullable=False)
    reconciliation_scope: Mapped[str] = mapped_column(String(24), nullable=False)
    source_side: Mapped[str] = mapped_column(String(24), nullable=False)
    tolerance_policy_version: Mapped[str] = mapped_column(
        String(16), nullable=False, default="v1"
    )
    external_position_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    run_key_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    is_legacy_backfill: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ledger_value: Mapped[Decimal | None] = mapped_column(Numeric(28, 12), nullable=True)
    external_value: Mapped[Decimal | None] = mapped_column(Numeric(28, 12), nullable=True)
    difference: Mapped[Decimal | None] = mapped_column(Numeric(28, 12), nullable=True)
    tolerance_used: Mapped[Decimal] = mapped_column(
        Numeric(28, 12), nullable=False, default=Decimal("0")
    )
    unit_or_currency: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    resolution_txn_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    resolution_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    methodology_difference: Mapped[str | None] = mapped_column(String(32), nullable=True)
    fx_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    folio_verification_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
