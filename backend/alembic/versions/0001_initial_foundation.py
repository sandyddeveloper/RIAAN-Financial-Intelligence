"""Initial RIAAN Wealth foundation schema (Task 2).

Creates only the 7 foundation entities, enforces read-only broker CHECK constraint,
adds append-only immutability trigger on ``audit_events``, and seeds zero-cost
data provider registry metadata.

Revision ID: 0001_initial_foundation
Revises:
Create Date: 2026-12-27 05:30:00+00:00
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Sequence, Union
from uuid import uuid4

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_foundation"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SEED_PROVIDERS = [
    ("amfi_nav", "AMFI NAVAll.txt", "free", "https://www.amfiindia.com/spages/navall.txt", False, 6, "Official daily Indian mutual fund NAV."),
    ("mfapi", "MFAPI Historical NAV", "free", "https://api.mfapi.in", False, 30, "Community-run free Indian MF historical NAV API."),
    ("cams_cas", "CAMS CAS PDF (Local)", "manual_import", None, False, 0, "Local offline PDF import for CAMS/KFintech mutual funds."),
    ("kfintech_cas", "KFintech CAS PDF (Local)", "manual_import", None, False, 0, "Local offline PDF import for KFintech/CAMS mutual funds."),
    ("nsdl_cdsl_cas", "NSDL/CDSL CAS PDF (Local)", "manual_import", None, False, 0, "Local offline demat + MF CAS import."),
    ("groww_csv", "Groww CSV/Contract Note", "manual_import", None, False, 0, "Zero-cost authoritative Groww export import."),
    ("groww_trial_readonly", "Groww API (Free Trial, Read-Only)", "free_trial", "https://groww.in/trade-api", True, 30, "Optional read-only portfolio check; excludes live data & backtesting."),
    ("nse_bhavcopy", "NSE EOD Bhavcopy", "free", "https://www.nseindia.com", False, 10, "Official daily NSE EOD prices & delivery volume."),
    ("yfinance", "Yahoo Finance (yfinance)", "unofficial", None, False, 20, "Personal research fallback for global equities, ETFs & .NS/.BO."),
    ("ccxt_public", "CCXT Public Crypto Feeds", "free", None, False, 60, "Unauthenticated public crypto OHLCV only (zero API keys)."),
    ("fred", "FRED Macro Indicators", "free", "https://api.stlouisfed.org/fred", True, 60, "Free API key required for US/global macro series."),
    ("rbi_dbie", "RBI DBIE / FBIL Reference", "free", "https://data.rbi.org.in", False, 6, "Indian macro indicators & USD/INR reference rate."),
]


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=20), nullable=False, server_default="owner"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("role IN ('owner', 'viewer')", name="ck_users_valid_user_role"),
        sa.UniqueConstraint("email", name="uq_users_email"),
    )
    op.create_index("ix_users_email", "users", ["email"], unique=True)

    op.create_table(
        "user_settings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("base_currency", sa.String(length=3), nullable=False, server_default="INR"),
        sa.Column("timezone", sa.String(length=64), nullable=False, server_default="Asia/Kolkata"),
        sa.Column("risk_profile", sa.String(length=24), nullable=False, server_default="moderate"),
        sa.Column("preferred_local_model", sa.String(length=120), nullable=True),
        sa.Column("preferences", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_user_settings_user_id_users", ondelete="CASCADE"),
        sa.UniqueConstraint("user_id", name="uq_user_settings_user_id"),
        sa.CheckConstraint(
            "risk_profile IN ('conservative', 'moderate', 'balanced', 'growth', 'aggressive')",
            name="ck_user_settings_valid_risk_profile",
        ),
        sa.CheckConstraint("char_length(base_currency) = 3", name="ck_user_settings_base_currency_iso3"),
    )

    op.create_table(
        "auth_sessions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("refresh_token_hash", sa.String(length=64), nullable=False),
        sa.Column("client_label", sa.String(length=120), nullable=True),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.Column("user_agent", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoke_reason", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_auth_sessions_user_id_users", ondelete="CASCADE"),
        sa.UniqueConstraint("refresh_token_hash", name="uq_auth_sessions_refresh_token_hash"),
    )
    op.create_index("ix_auth_sessions_refresh_token_hash", "auth_sessions", ["refresh_token_hash"], unique=True)
    op.create_index("ix_auth_sessions_user_active", "auth_sessions", ["user_id", "revoked_at", "expires_at"])

    op.create_table(
        "broker_connections",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("broker_code", sa.String(length=40), nullable=False),
        sa.Column("label", sa.String(length=80), nullable=False),
        sa.Column("access_mode", sa.String(length=16), nullable=False, server_default="read_only"),
        sa.Column("capabilities", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("secret_ref_encrypted", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="configured"),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_broker_connections_user_id_users", ondelete="CASCADE"),
        sa.CheckConstraint("access_mode = 'read_only'", name="ck_broker_connections_broker_read_only_only"),
        sa.CheckConstraint("status IN ('configured', 'active', 'disabled', 'error')", name="ck_broker_connections_valid_broker_status"),
        sa.UniqueConstraint("user_id", "broker_code", "label", name="uq_broker_connections_broker_conn_user_code_label"),
    )
    op.create_index("ix_broker_connections_user_status", "broker_connections", ["user_id", "status"])

    op.create_table(
        "data_providers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("code", sa.String(length=48), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("category", sa.String(length=24), nullable=False),
        sa.Column("base_url", sa.String(length=255), nullable=True),
        sa.Column("requires_auth", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("is_read_only", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("rate_limit_rpm", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("circuit_state", sa.String(length=16), nullable=False, server_default="closed"),
        sa.Column("cooldown_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("code", name="uq_data_providers_code"),
        sa.CheckConstraint(
            "category IN ('free', 'free_trial', 'manual_import', 'unofficial', 'restricted', 'paid')",
            name="ck_data_providers_valid_provider_category",
        ),
        sa.CheckConstraint("circuit_state IN ('closed', 'open', 'half_open')", name="ck_data_providers_valid_circuit_state"),
        sa.CheckConstraint("rate_limit_rpm >= 0", name="ck_data_providers_non_negative_rpm"),
    )
    op.create_index("ix_data_providers_code", "data_providers", ["code"], unique=True)

    op.create_table(
        "audit_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("event_type", sa.String(length=80), nullable=False),
        sa.Column("actor_type", sa.String(length=24), nullable=False, server_default="system"),
        sa.Column("actor_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("resource_type", sa.String(length=64), nullable=True),
        sa.Column("resource_id", sa.String(length=120), nullable=True),
        sa.Column("action_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("prev_event_hash", sa.String(length=64), nullable=False),
        sa.Column("event_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], name="fk_audit_events_actor_id_users", ondelete="SET NULL"),
        sa.UniqueConstraint("seq", name="uq_audit_events_seq"),
        sa.UniqueConstraint("event_hash", name="uq_audit_events_event_hash"),
        sa.CheckConstraint("seq >= 1", name="ck_audit_events_positive_seq"),
        sa.CheckConstraint("char_length(prev_event_hash) = 64", name="ck_audit_events_prev_hash_sha256"),
        sa.CheckConstraint("char_length(event_hash) = 64", name="ck_audit_events_event_hash_sha256"),
        sa.CheckConstraint("actor_type IN ('user', 'system', 'scheduler', 'security')", name="ck_audit_events_valid_actor_type"),
    )
    op.create_index("ix_audit_events_seq", "audit_events", ["seq"], unique=True)
    op.create_index("ix_audit_events_type_created", "audit_events", ["event_type", "created_at"])
    op.create_index("ix_audit_events_actor_created", "audit_events", ["actor_id", "created_at"])

    op.create_table(
        "system_config",
        sa.Column("key", sa.String(length=100), primary_key=True, nullable=False),
        sa.Column("value_text", sa.Text(), nullable=False),
        sa.Column("is_secret", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("description", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    # Enforce strict append-only immutability on audit_events at the database level.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION prevent_audit_events_mutation()
        RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION 'audit_events is append-only; % operations are forbidden', TG_OP;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_audit_events_append_only
        BEFORE UPDATE OR DELETE ON audit_events
        FOR EACH ROW
        EXECUTE FUNCTION prevent_audit_events_mutation();
        """
    )

    # Seed zero-cost data provider registry & default non-secret system config.
    now = datetime.now(timezone.utc)
    providers_table = sa.table(
        "data_providers",
        sa.column("id", postgresql.UUID(as_uuid=True)),
        sa.column("code", sa.String),
        sa.column("name", sa.String),
        sa.column("category", sa.String),
        sa.column("base_url", sa.String),
        sa.column("requires_auth", sa.Boolean),
        sa.column("is_read_only", sa.Boolean),
        sa.column("is_enabled", sa.Boolean),
        sa.column("rate_limit_rpm", sa.Integer),
        sa.column("circuit_state", sa.String),
        sa.column("notes", sa.Text),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    op.bulk_insert(
        providers_table,
        [
            {
                "id": uuid4(),
                "code": code,
                "name": name,
                "category": category,
                "base_url": base_url,
                "requires_auth": req_auth,
                "is_read_only": True,
                "is_enabled": category in ("free", "manual_import", "unofficial"),
                "rate_limit_rpm": rpm,
                "circuit_state": "closed",
                "notes": notes,
                "created_at": now,
                "updated_at": now,
            }
            for code, name, category, base_url, req_auth, rpm, notes in _SEED_PROVIDERS
        ],
    )

    sys_config_table = sa.table(
        "system_config",
        sa.column("key", sa.String),
        sa.column("value_text", sa.Text),
        sa.column("is_secret", sa.Boolean),
        sa.column("description", sa.String),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    op.bulk_insert(
        sys_config_table,
        [
            {
                "key": "autonomy_mode",
                "value_text": "recommendation_only",
                "is_secret": False,
                "description": "Strict system autonomy boundary.",
                "created_at": now,
                "updated_at": now,
            },
            {
                "key": "default_base_currency",
                "value_text": "INR",
                "is_secret": False,
                "description": "Default portfolio reporting currency.",
                "created_at": now,
                "updated_at": now,
            },
            {
                "key": "schema_phase",
                "value_text": "task_2_foundation",
                "is_secret": False,
                "description": "Current deployed RIAAN Wealth schema milestone.",
                "created_at": now,
                "updated_at": now,
            },
        ],
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_audit_events_append_only ON audit_events;")
    op.execute("DROP FUNCTION IF EXISTS prevent_audit_events_mutation();")
    op.drop_table("system_config")
    op.drop_table("audit_events")
    op.drop_table("data_providers")
    op.drop_table("broker_connections")
    op.drop_table("auth_sessions")
    op.drop_table("user_settings")
    op.drop_table("users")
