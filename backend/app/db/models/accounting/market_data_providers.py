"""Market data provider credentials, half-open probe leases, and sync-run audit ORM models."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UtcTimestampMixin


class MarketDataProviderCredential(Base, UtcTimestampMixin):
    """Encrypted credential storage for market data providers (system or user BYOK scope)."""

    __tablename__ = "market_data_provider_credentials"
    __table_args__ = (
        CheckConstraint("scope_type IN ('system', 'user')", name="ck_md_cred_valid_scope"),
        CheckConstraint(
            "(scope_type = 'system' AND user_id IS NULL) OR "
            "(scope_type = 'user' AND user_id IS NOT NULL)",
            name="ck_md_cred_scope_user_match",
        ),
        CheckConstraint("credential_version >= 1", name="ck_md_cred_pos_cred_ver"),
        CheckConstraint("encryption_key_version >= 1", name="ck_md_cred_pos_enc_ver"),
        CheckConstraint(
            "auth_status IN ('valid', 'invalid', 'rotated')",
            name="ck_md_cred_valid_auth_status",
        ),
        Index(
            "uq_md_cred_active_system",
            "provider_id",
            unique=True,
            postgresql_where=text("scope_type = 'system' AND is_active = true"),
        ),
        Index(
            "uq_md_cred_active_user",
            "provider_id",
            "user_id",
            unique=True,
            postgresql_where=text("scope_type = 'user' AND is_active = true"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    provider_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("data_providers.id", ondelete="RESTRICT"),
        nullable=False,
    )
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False)
    user_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    encrypted_secret: Mapped[str] = mapped_column(Text, nullable=False)
    credential_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    encryption_key_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    auth_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="valid", server_default=text("'valid'")
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MarketDataProbeReservation(Base):
    """Individual half-open circuit-breaker probe lease with independent expiry."""

    __tablename__ = "market_data_probe_reservations"
    __table_args__ = (
        CheckConstraint("expires_at > reserved_at", name="ck_md_probe_valid_expiry"),
        CheckConstraint(
            "released_at IS NULL OR released_at >= reserved_at",
            name="ck_md_probe_valid_release",
        ),
        Index(
            "ix_md_probe_active",
            "provider_id",
            "expires_at",
            postgresql_where=text("released_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    provider_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("data_providers.id", ondelete="RESTRICT"),
        nullable=False,
    )
    reservation_token: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), nullable=False, unique=True, default=uuid4
    )
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MarketDataSyncRun(Base, UtcTimestampMixin):
    """Durable, idempotency-scoped audit record for market-data sync executions."""

    __tablename__ = "market_data_sync_runs"
    __table_args__ = (
        CheckConstraint(
            "run_type IN ('PRICES', 'FX_RATES', 'MIXED')",
            name="ck_md_sync_valid_run_type",
        ),
        CheckConstraint(
            "status IN ('QUEUED', 'RUNNING', 'COMPLETED', 'PARTIAL', 'FAILED', 'CANCELLED')",
            name="ck_md_sync_valid_status",
        ),
        CheckConstraint("requested_count >= 0", name="ck_md_sync_non_neg_req"),
        CheckConstraint("ingested_count >= 0", name="ck_md_sync_non_neg_ing"),
        CheckConstraint("skipped_count >= 0", name="ck_md_sync_non_neg_skip"),
        CheckConstraint("error_count >= 0", name="ck_md_sync_non_neg_err"),
        CheckConstraint(
            "(status IN ('COMPLETED', 'PARTIAL') AND "
            "ingested_count + skipped_count + error_count = requested_count) OR "
            "(status IN ('QUEUED', 'RUNNING', 'FAILED', 'CANCELLED') AND "
            "ingested_count + skipped_count + error_count <= requested_count)",
            name="ck_md_sync_terminal_counts",
        ),
        CheckConstraint(
            "(status IN ('QUEUED', 'RUNNING') AND completed_at IS NULL) OR "
            "(status IN ('COMPLETED', 'PARTIAL', 'FAILED', 'CANCELLED') AND completed_at IS NOT NULL)",
            name="ck_md_sync_completed_ts",
        ),
        CheckConstraint(
            "from_date IS NULL OR to_date IS NULL OR from_date <= to_date",
            name="ck_md_sync_valid_date_range",
        ),
        CheckConstraint("heartbeat_at >= started_at", name="ck_md_sync_valid_heartbeat"),
        CheckConstraint("char_length(request_sha256) = 64", name="ck_md_sync_sha256_len"),
        Index(
            "uq_md_sync_user_prov_idemp",
            "user_id",
            "provider_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index(
            "ix_md_sync_user_prov_started",
            "user_id",
            "provider_id",
            "started_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    provider_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("data_providers.id", ondelete="RESTRICT"),
        nullable=False,
    )
    run_type: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    requested_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    ingested_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    skipped_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    error_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    from_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    to_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    sanitized_params_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    provider_version: Mapped[str | None] = mapped_column(String(48), nullable=True)
    failure_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MarketDataParquetCatalog(Base, UtcTimestampMixin):
    """Catalog index pointing to immutable, checksum-verified Parquet partition generations."""

    __tablename__ = "market_data_parquet_catalog"
    __table_args__ = (
        CheckConstraint(
            "dataset_kind IN ('PRICES', 'FX_RATES')",
            name="ck_md_parquet_valid_dataset_kind",
        ),
        CheckConstraint(
            "interval IS NULL OR interval IN ('1D', '1H', 'SPOT', 'NAV')",
            name="ck_md_parquet_valid_interval",
        ),
        CheckConstraint(
            "rate_type IS NULL OR rate_type IN ('REFERENCE_EOD', 'SPOT', 'MANUAL', 'INVERSE_DERIVED')",
            name="ck_md_parquet_valid_rate_type",
        ),
        CheckConstraint(
            "(dataset_kind = 'PRICES' AND instrument_id IS NOT NULL "
            "AND interval IS NOT NULL AND rate_type IS NULL "
            "AND base_currency IS NULL AND quote_currency IS NULL) OR "
            "(dataset_kind = 'FX_RATES' AND instrument_id IS NULL "
            "AND interval IS NULL AND rate_type IS NOT NULL AND is_adjusted = false "
            "AND base_currency IS NOT NULL AND quote_currency IS NOT NULL "
            "AND base_currency <> quote_currency)",
            name="ck_md_parquet_partition_identity",
        ),
        CheckConstraint("partition_year BETWEEN 1900 AND 2200", name="ck_md_parquet_valid_year"),
        CheckConstraint("file_sha256 ~ '^[0-9a-f]{64}$'", name="ck_md_parquet_sha256_hex"),
        CheckConstraint("file_size_bytes >= 0", name="ck_md_parquet_non_neg_size"),
        CheckConstraint("row_count > 0", name="ck_md_parquet_pos_rows"),
        CheckConstraint("max_date >= min_date", name="ck_md_parquet_valid_dates"),
        CheckConstraint("max_timestamp >= min_timestamp", name="ck_md_parquet_valid_timestamps"),
        UniqueConstraint("relative_path", name="uq_md_parquet_rel_path"),
        Index(
            "uq_md_parquet_prices_part",
            "instrument_id",
            "provider_id",
            "interval",
            "is_adjusted",
            "partition_year",
            unique=True,
            postgresql_where=text("dataset_kind = 'PRICES'"),
        ),
        Index(
            "uq_md_parquet_fx_part",
            "base_currency",
            "quote_currency",
            "provider_id",
            "rate_type",
            "partition_year",
            unique=True,
            postgresql_where=text("dataset_kind = 'FX_RATES'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    dataset_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    instrument_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("financial_instruments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    base_currency: Mapped[str | None] = mapped_column(String(10), nullable=True)
    quote_currency: Mapped[str | None] = mapped_column(String(10), nullable=True)
    provider_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("data_providers.id", ondelete="RESTRICT"),
        nullable=False,
    )
    interval: Mapped[str | None] = mapped_column(String(8), nullable=True)
    rate_type: Mapped[str | None] = mapped_column(String(24), nullable=True)
    is_adjusted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    partition_year: Mapped[int] = mapped_column(Integer, nullable=False)
    generation_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    relative_path: Mapped[str] = mapped_column(String(255), nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    min_date: Mapped[date] = mapped_column(Date, nullable=False)
    max_date: Mapped[date] = mapped_column(Date, nullable=False)
    min_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    max_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    schema_version: Mapped[str] = mapped_column(
        String(16), nullable=False, default="v1", server_default=text("'v1'")
    )
    source_snapshot_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
