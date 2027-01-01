"""Add market_data_parquet_catalog table for immutable Parquet archive partitions (Phase A7.1).

Revision ID: 0013_parquet_catalog
Revises: 0012_provider_mappings
Create Date: 2027-01-02 04:20:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013_parquet_catalog"
down_revision: Union[str, None] = "0012_provider_mappings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "market_data_parquet_catalog",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("dataset_kind", sa.String(length=16), nullable=False),
        sa.Column(
            "instrument_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("financial_instruments.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("base_currency", sa.String(length=10), nullable=True),
        sa.Column("quote_currency", sa.String(length=10), nullable=True),
        sa.Column(
            "provider_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("data_providers.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("interval", sa.String(length=8), nullable=True),
        sa.Column("rate_type", sa.String(length=24), nullable=True),
        sa.Column(
            "is_adjusted",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("partition_year", sa.Integer(), nullable=False),
        sa.Column("generation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("relative_path", sa.String(length=255), nullable=False),
        sa.Column("file_sha256", sa.String(length=64), nullable=False),
        sa.Column("file_size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("min_date", sa.Date(), nullable=False),
        sa.Column("max_date", sa.Date(), nullable=False),
        sa.Column("min_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("max_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "schema_version",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'v1'"),
        ),
        sa.Column("source_snapshot_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "dataset_kind IN ('PRICES', 'FX_RATES')",
            name="ck_md_parquet_valid_dataset_kind",
        ),
        sa.CheckConstraint(
            "interval IS NULL OR interval IN ('1D', '1H', 'SPOT', 'NAV')",
            name="ck_md_parquet_valid_interval",
        ),
        sa.CheckConstraint(
            "rate_type IS NULL OR rate_type IN ('REFERENCE_EOD', 'SPOT', 'MANUAL', 'INVERSE_DERIVED')",
            name="ck_md_parquet_valid_rate_type",
        ),
        sa.CheckConstraint(
            "(dataset_kind = 'PRICES' AND instrument_id IS NOT NULL "
            "AND interval IS NOT NULL AND rate_type IS NULL "
            "AND base_currency IS NULL AND quote_currency IS NULL) OR "
            "(dataset_kind = 'FX_RATES' AND instrument_id IS NULL "
            "AND interval IS NULL AND rate_type IS NOT NULL AND is_adjusted = false "
            "AND base_currency IS NOT NULL AND quote_currency IS NOT NULL "
            "AND base_currency <> quote_currency)",
            name="ck_md_parquet_partition_identity",
        ),
        sa.CheckConstraint(
            "partition_year BETWEEN 1900 AND 2200",
            name="ck_md_parquet_valid_year",
        ),
        sa.CheckConstraint(
            "file_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_md_parquet_sha256_hex",
        ),
        sa.CheckConstraint(
            "file_size_bytes >= 0",
            name="ck_md_parquet_non_neg_size",
        ),
        sa.CheckConstraint(
            "row_count > 0",
            name="ck_md_parquet_pos_rows",
        ),
        sa.CheckConstraint(
            "max_date >= min_date",
            name="ck_md_parquet_valid_dates",
        ),
        sa.CheckConstraint(
            "max_timestamp >= min_timestamp",
            name="ck_md_parquet_valid_timestamps",
        ),
        sa.UniqueConstraint("relative_path", name="uq_md_parquet_rel_path"),
    )
    op.create_index(
        "uq_md_parquet_prices_part",
        "market_data_parquet_catalog",
        ["instrument_id", "provider_id", "interval", "is_adjusted", "partition_year"],
        unique=True,
        postgresql_where=sa.text("dataset_kind = 'PRICES'"),
    )
    op.create_index(
        "uq_md_parquet_fx_part",
        "market_data_parquet_catalog",
        ["base_currency", "quote_currency", "provider_id", "rate_type", "partition_year"],
        unique=True,
        postgresql_where=sa.text("dataset_kind = 'FX_RATES'"),
    )


def downgrade() -> None:
    op.drop_index("uq_md_parquet_fx_part", table_name="market_data_parquet_catalog")
    op.drop_index("uq_md_parquet_prices_part", table_name="market_data_parquet_catalog")
    op.drop_table("market_data_parquet_catalog")
