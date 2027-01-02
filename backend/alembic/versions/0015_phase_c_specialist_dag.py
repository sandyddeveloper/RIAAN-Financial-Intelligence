"""Add Phase C specialist DAG tables and research_runs.execution_mode.

Revision ID: 0015_phase_c_specialist_dag
Revises: 0014_riaan_ai_core
Create Date: 2027-01-02 10:50:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0015_phase_c_specialist_dag"
down_revision: Union[str, None] = "0014_riaan_ai_core"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "research_runs",
        sa.Column(
            "execution_mode",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'single'"),
        ),
    )
    op.create_check_constraint(
        "ck_research_runs_valid_execution_mode",
        "research_runs",
        "execution_mode IN ('single', 'dag')",
    )

    op.create_table(
        "specialist_node_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("research_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("agent_code", sa.String(length=64), nullable=False),
        sa.Column("tier", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column(
            "depends_on_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("output_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("output_sha256", sa.String(length=64), nullable=True),
        sa.Column(
            "evidence_codes_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("model_calls", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("tool_calls", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "latency_ms",
            sa.Numeric(precision=12, scale=2),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_summary", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.ForeignKeyConstraint(
            ["research_run_id", "user_id"],
            ["research_runs.id", "research_runs.user_id"],
            ondelete="CASCADE",
            name="fk_specialist_node_runs_run_user",
        ),
        sa.UniqueConstraint(
            "research_run_id",
            "agent_code",
            name="uq_specialist_node_runs_run_agent",
        ),
        sa.CheckConstraint("tier BETWEEN 1 AND 3", name="ck_specialist_node_runs_valid_tier"),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'degraded', 'failed', 'skipped', 'cancelled')",
            name="ck_specialist_node_runs_valid_status",
        ),
        sa.CheckConstraint(
            "model_calls >= 0", name="ck_specialist_node_runs_non_neg_model_calls"
        ),
        sa.CheckConstraint(
            "tool_calls >= 0", name="ck_specialist_node_runs_non_neg_tool_calls"
        ),
        sa.CheckConstraint(
            "latency_ms >= 0", name="ck_specialist_node_runs_non_neg_latency"
        ),
        sa.CheckConstraint(
            "output_sha256 IS NULL OR char_length(output_sha256) = 64",
            name="ck_specialist_node_runs_output_sha256_len",
        ),
        sa.CheckConstraint(
            "status NOT IN ('completed', 'degraded') OR (output_json IS NOT NULL AND output_sha256 IS NOT NULL)",
            name="ck_specialist_node_runs_completed_has_output",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(depends_on_json) = 'array'",
            name="ck_specialist_node_runs_depends_on_array",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(evidence_codes_json) = 'array'",
            name="ck_specialist_node_runs_evidence_codes_array",
        ),
        sa.CheckConstraint(
            "output_json IS NULL OR jsonb_typeof(output_json) = 'object'",
            name="ck_specialist_node_runs_output_object",
        ),
        sa.CheckConstraint(
            "error_summary IS NULL OR char_length(error_summary) <= 2000",
            name="ck_specialist_node_runs_error_summary_len",
        ),
        sa.CheckConstraint(
            "completed_at IS NULL OR started_at IS NULL OR completed_at >= started_at",
            name="ck_specialist_node_runs_timestamp_order",
        ),
    )
    op.create_index(
        "ix_specialist_node_runs_run_status",
        "specialist_node_runs",
        ["research_run_id", "status"],
    )

    op.create_table(
        "reviewer_verdicts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("research_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("verdict", sa.String(length=32), nullable=False),
        sa.Column(
            "unverified_claims_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "mandatory_caveats_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "policy_violations_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("critique_summary", sa.Text(), nullable=False),
        sa.Column("verdict_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["research_run_id", "user_id"],
            ["research_runs.id", "research_runs.user_id"],
            ondelete="CASCADE",
            name="fk_reviewer_verdicts_run_user",
        ),
        sa.UniqueConstraint("research_run_id", name="uq_reviewer_verdicts_run"),
        sa.CheckConstraint(
            "verdict IN ('approved', 'approved_with_caveats', 'rejected_unverified')",
            name="ck_reviewer_verdicts_valid_verdict",
        ),
        sa.CheckConstraint(
            "unverified_claims_count >= 0",
            name="ck_reviewer_verdicts_non_neg_unverified",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(mandatory_caveats_json) = 'array'",
            name="ck_reviewer_verdicts_caveats_array",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(policy_violations_json) = 'array'",
            name="ck_reviewer_verdicts_violations_array",
        ),
        sa.CheckConstraint(
            "char_length(critique_summary) BETWEEN 1 AND 4000",
            name="ck_reviewer_verdicts_critique_len",
        ),
        sa.CheckConstraint(
            "char_length(verdict_sha256) = 64",
            name="ck_reviewer_verdicts_sha256_len",
        ),
    )


def downgrade() -> None:
    op.drop_table("reviewer_verdicts")
    op.drop_index("ix_specialist_node_runs_run_status", table_name="specialist_node_runs")
    op.drop_table("specialist_node_runs")
    op.drop_constraint(
        "ck_research_runs_valid_execution_mode", "research_runs", type_="check"
    )
    op.drop_column("research_runs", "execution_mode")
