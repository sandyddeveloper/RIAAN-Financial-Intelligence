"""Add Phase B1 RIAAN Core AI tables: llm_provider_configs, research_runs, evidence_ledger, research_memory.

Revision ID: 0014_riaan_ai_core
Revises: 0013_parquet_catalog
Create Date: 2027-01-02 08:25:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014_riaan_ai_core"
down_revision: Union[str, None] = "0013_parquet_catalog"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "llm_provider_configs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider_code", sa.String(length=32), nullable=False),
        sa.Column("config_name", sa.String(length=64), nullable=False, server_default=sa.text("'default'")),
        sa.Column("is_local", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("endpoint_url", sa.String(length=255), nullable=True),
        sa.Column("default_model", sa.String(length=120), nullable=False),
        sa.Column("cloud_egress_allowed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("encrypted_api_key", sa.Text(), nullable=True),
        sa.Column("encryption_key_version", sa.Integer(), nullable=True),
        sa.Column("credential_version", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("key_fingerprint", sa.String(length=16), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deactivated_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.UniqueConstraint("id", "user_id", name="uq_llm_provider_configs_id_user"),
        sa.UniqueConstraint(
            "user_id",
            "provider_code",
            "config_name",
            name="uq_llm_provider_configs_user_prov_name",
        ),
        sa.CheckConstraint(
            "provider_code IN ('ollama', 'gemini', 'anthropic', 'openai_compatible')",
            name="ck_llm_provider_configs_valid_provider",
        ),
        sa.CheckConstraint(
            "is_local = (provider_code = 'ollama')",
            name="ck_llm_provider_configs_local_matches_ollama",
        ),
        sa.CheckConstraint(
            "credential_version >= 0",
            name="ck_llm_provider_configs_non_negative_cred_ver",
        ),
        sa.CheckConstraint(
            "(encrypted_api_key IS NULL) = (encryption_key_version IS NULL)",
            name="ck_llm_provider_configs_key_and_ver_paired",
        ),
        sa.CheckConstraint(
            "NOT is_local OR (encrypted_api_key IS NULL AND cloud_egress_allowed = false AND credential_version = 0)",
            name="ck_llm_provider_configs_ollama_no_cloud_secret",
        ),
    )
    op.create_index(
        "ix_llm_provider_configs_user_active",
        "llm_provider_configs",
        ["user_id", "is_active"],
    )

    op.create_table(
        "research_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("provider_config_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("llm_provider", sa.String(length=32), nullable=False),
        sa.Column("llm_model", sa.String(length=120), nullable=False),
        sa.Column("cloud_egress_used", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("query_text", sa.Text(), nullable=False),
        sa.Column("query_sha256", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False, server_default=sa.text("'running'")),
        sa.Column("stall_triggered", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("recommendation_sha256", sa.String(length=64), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_summary", sa.Text(), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.UniqueConstraint("id", "user_id", name="uq_research_runs_id_user"),
        sa.ForeignKeyConstraint(
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_research_runs_portfolio_user",
        ),
        sa.ForeignKeyConstraint(
            ["provider_config_id", "user_id"],
            ["llm_provider_configs.id", "llm_provider_configs.user_id"],
            ondelete="RESTRICT",
            name="fk_research_runs_provider_config_user",
        ),
        sa.CheckConstraint(
            "char_length(query_text) >= 1 AND char_length(query_text) <= 8000",
            name="ck_research_runs_query_text_len",
        ),
        sa.CheckConstraint(
            "llm_provider IN ('ollama', 'gemini', 'anthropic', 'openai_compatible')",
            name="ck_research_runs_valid_provider",
        ),
        sa.CheckConstraint(
            "status IN ('running', 'completed', 'degraded', 'failed', 'cancelled')",
            name="ck_research_runs_valid_status",
        ),
        sa.CheckConstraint(
            "char_length(query_sha256) = 64",
            name="ck_research_runs_query_sha256_len",
        ),
        sa.CheckConstraint(
            "recommendation_sha256 IS NULL OR char_length(recommendation_sha256) = 64",
            name="ck_research_runs_rec_sha256_len",
        ),
        sa.CheckConstraint(
            "status = 'running' OR completed_at IS NOT NULL",
            name="ck_research_runs_terminal_has_completed_at",
        ),
    )
    op.create_index("ix_research_runs_user_created", "research_runs", ["user_id", "created_at"])

    op.create_table(
        "evidence_ledger",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("research_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("evidence_code", sa.String(length=16), nullable=False),
        sa.Column("tool_name", sa.String(length=64), nullable=False),
        sa.Column("source_type", sa.String(length=32), nullable=False),
        sa.Column("source_ref", sa.String(length=255), nullable=False),
        sa.Column("data_sha256", sa.String(length=64), nullable=False),
        sa.Column("as_of_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "payload_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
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
        sa.UniqueConstraint(
            "research_run_id",
            "evidence_code",
            name="uq_evidence_ledger_run_code",
        ),
        sa.ForeignKeyConstraint(
            ["research_run_id", "user_id"],
            ["research_runs.id", "research_runs.user_id"],
            ondelete="CASCADE",
            name="fk_evidence_ledger_run_user",
        ),
        sa.CheckConstraint(
            "evidence_code ~ '^E[1-9][0-9]*$'",
            name="ck_evidence_ledger_code_format",
        ),
        sa.CheckConstraint(
            "char_length(data_sha256) = 64",
            name="ck_evidence_ledger_data_sha256_len",
        ),
    )
    op.create_index("ix_evidence_ledger_run_id", "evidence_ledger", ["research_run_id"])

    op.create_table(
        "research_memory",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("source_run_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("memory_key", sa.String(length=120), nullable=False),
        sa.Column("content_text", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "tags_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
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
        sa.UniqueConstraint("user_id", "memory_key", name="uq_research_memory_user_key"),
        sa.ForeignKeyConstraint(
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_research_memory_portfolio_user",
        ),
        sa.ForeignKeyConstraint(
            ["source_run_id", "user_id"],
            ["research_runs.id", "research_runs.user_id"],
            ondelete="RESTRICT",
            name="fk_research_memory_run_user",
        ),
        sa.CheckConstraint(
            "char_length(content_text) >= 1 AND char_length(content_text) <= 8000",
            name="ck_research_memory_content_len",
        ),
        sa.CheckConstraint(
            "char_length(content_sha256) = 64",
            name="ck_research_memory_content_sha256_len",
        ),
    )
    op.create_index("ix_research_memory_user_updated", "research_memory", ["user_id", "updated_at"])


def downgrade() -> None:
    op.drop_index("ix_research_memory_user_updated", table_name="research_memory")
    op.drop_table("research_memory")
    op.drop_index("ix_evidence_ledger_run_id", table_name="evidence_ledger")
    op.drop_table("evidence_ledger")
    op.drop_index("ix_research_runs_user_created", table_name="research_runs")
    op.drop_table("research_runs")
    op.drop_index("ix_llm_provider_configs_user_active", table_name="llm_provider_configs")
    op.drop_table("llm_provider_configs")
