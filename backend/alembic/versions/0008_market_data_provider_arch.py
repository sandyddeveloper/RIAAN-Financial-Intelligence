"""Add Phase A2.1 market data provider operational, credential, probe-lease, and sync-run schema.

Revision ID: 0008_market_data_provider_arch
Revises: 0007_tax_lot_durable_evidence
Create Date: 2027-01-01 19:15:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008_market_data_provider_arch"
down_revision: Union[str, None] = "0007_tax_lot_durable_evidence"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "data_providers",
        sa.Column("last_failure_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "data_providers",
        sa.Column(
            "consecutive_failures",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "data_providers",
        sa.Column(
            "max_half_open_probes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )
    op.add_column(
        "data_providers",
        sa.Column("rate_window_started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "data_providers",
        sa.Column(
            "rate_window_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "data_providers",
        sa.Column(
            "capabilities_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.create_check_constraint(
        "non_negative_failures",
        "data_providers",
        "consecutive_failures >= 0",
    )
    op.create_check_constraint(
        "positive_max_half_open_probes",
        "data_providers",
        "max_half_open_probes >= 1",
    )
    op.create_check_constraint(
        "non_negative_rate_window_count",
        "data_providers",
        "rate_window_count >= 0",
    )

    op.create_table(
        "market_data_provider_credentials",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "provider_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("data_providers.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("scope_type", sa.String(16), nullable=False),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("encrypted_secret", sa.Text(), nullable=False),
        sa.Column(
            "credential_version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "encryption_key_version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "auth_status",
            sa.String(16),
            nullable=False,
            server_default=sa.text("'valid'"),
        ),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.CheckConstraint("scope_type IN ('system', 'user')", name="ck_md_cred_valid_scope"),
        sa.CheckConstraint(
            "(scope_type = 'system' AND user_id IS NULL) OR "
            "(scope_type = 'user' AND user_id IS NOT NULL)",
            name="ck_md_cred_scope_user_match",
        ),
        sa.CheckConstraint("credential_version >= 1", name="ck_md_cred_pos_cred_ver"),
        sa.CheckConstraint("encryption_key_version >= 1", name="ck_md_cred_pos_enc_ver"),
        sa.CheckConstraint(
            "auth_status IN ('valid', 'invalid', 'rotated')",
            name="ck_md_cred_valid_auth_status",
        ),
    )
    op.create_index(
        "uq_md_cred_active_system",
        "market_data_provider_credentials",
        ["provider_id"],
        unique=True,
        postgresql_where=sa.text("scope_type = 'system' AND is_active = true"),
    )
    op.create_index(
        "uq_md_cred_active_user",
        "market_data_provider_credentials",
        ["provider_id", "user_id"],
        unique=True,
        postgresql_where=sa.text("scope_type = 'user' AND is_active = true"),
    )

    op.create_table(
        "market_data_probe_reservations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "provider_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("data_providers.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("reservation_token", postgresql.UUID(as_uuid=True), nullable=False, unique=True),
        sa.Column("reserved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("expires_at > reserved_at", name="ck_md_probe_valid_expiry"),
        sa.CheckConstraint(
            "released_at IS NULL OR released_at >= reserved_at",
            name="ck_md_probe_valid_release",
        ),
    )
    op.create_index(
        "ix_md_probe_active",
        "market_data_probe_reservations",
        ["provider_id", "expires_at"],
        postgresql_where=sa.text("released_at IS NULL"),
    )

    op.create_table(
        "market_data_sync_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "provider_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("data_providers.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("run_type", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column(
            "requested_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "ingested_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "skipped_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "error_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("from_date", sa.Date(), nullable=True),
        sa.Column("to_date", sa.Date(), nullable=True),
        sa.Column(
            "sanitized_params_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
        sa.Column("provider_version", sa.String(48), nullable=True),
        sa.Column("failure_category", sa.String(64), nullable=True),
        sa.Column("error_summary", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=False),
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
            "run_type IN ('PRICES', 'FX_RATES', 'MIXED')",
            name="ck_md_sync_valid_run_type",
        ),
        sa.CheckConstraint(
            "status IN ('QUEUED', 'RUNNING', 'COMPLETED', 'PARTIAL', 'FAILED', 'CANCELLED')",
            name="ck_md_sync_valid_status",
        ),
        sa.CheckConstraint("requested_count >= 0", name="ck_md_sync_non_neg_req"),
        sa.CheckConstraint("ingested_count >= 0", name="ck_md_sync_non_neg_ing"),
        sa.CheckConstraint("skipped_count >= 0", name="ck_md_sync_non_neg_skip"),
        sa.CheckConstraint("error_count >= 0", name="ck_md_sync_non_neg_err"),
        sa.CheckConstraint(
            "(status IN ('COMPLETED', 'PARTIAL') AND "
            "ingested_count + skipped_count + error_count = requested_count) OR "
            "(status IN ('QUEUED', 'RUNNING', 'FAILED', 'CANCELLED') AND "
            "ingested_count + skipped_count + error_count <= requested_count)",
            name="ck_md_sync_terminal_counts",
        ),
        sa.CheckConstraint(
            "(status IN ('QUEUED', 'RUNNING') AND completed_at IS NULL) OR "
            "(status IN ('COMPLETED', 'PARTIAL', 'FAILED', 'CANCELLED') AND completed_at IS NOT NULL)",
            name="ck_md_sync_completed_ts",
        ),
        sa.CheckConstraint(
            "from_date IS NULL OR to_date IS NULL OR from_date <= to_date",
            name="ck_md_sync_valid_date_range",
        ),
        sa.CheckConstraint("heartbeat_at >= started_at", name="ck_md_sync_valid_heartbeat"),
        sa.CheckConstraint("char_length(request_sha256) = 64", name="ck_md_sync_sha256_len"),
    )
    op.create_index(
        "uq_md_sync_user_prov_idemp",
        "market_data_sync_runs",
        ["user_id", "provider_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "ix_md_sync_user_prov_started",
        "market_data_sync_runs",
        ["user_id", "provider_id", "started_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_md_sync_user_prov_started", table_name="market_data_sync_runs")
    op.drop_index("uq_md_sync_user_prov_idemp", table_name="market_data_sync_runs")
    op.drop_table("market_data_sync_runs")

    op.drop_index("ix_md_probe_active", table_name="market_data_probe_reservations")
    op.drop_table("market_data_probe_reservations")

    op.drop_index("uq_md_cred_active_user", table_name="market_data_provider_credentials")
    op.drop_index("uq_md_cred_active_system", table_name="market_data_provider_credentials")
    op.drop_table("market_data_provider_credentials")

    op.drop_constraint("non_negative_rate_window_count", "data_providers", type_="check")
    op.drop_constraint("positive_max_half_open_probes", "data_providers", type_="check")
    op.drop_constraint("non_negative_failures", "data_providers", type_="check")
    op.drop_column("data_providers", "capabilities_json")
    op.drop_column("data_providers", "rate_window_count")
    op.drop_column("data_providers", "rate_window_started_at")
    op.drop_column("data_providers", "max_half_open_probes")
    op.drop_column("data_providers", "consecutive_failures")
    op.drop_column("data_providers", "last_failure_at")
