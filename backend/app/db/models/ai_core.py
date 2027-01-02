"""Phase B1 RIAAN Core AI ORM models: LLM configs, research runs, evidence ledger, & memory."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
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


class LlmProviderConfig(Base, UtcTimestampMixin):
    """Per-user LLM provider configuration and encrypted BYOK cloud credentials."""

    __tablename__ = "llm_provider_configs"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_llm_provider_configs_id_user"),
        UniqueConstraint(
            "user_id",
            "provider_code",
            "config_name",
            name="uq_llm_provider_configs_user_prov_name",
        ),
        CheckConstraint(
            "provider_code IN ('ollama', 'gemini', 'anthropic', 'openai_compatible')",
            name="ck_llm_provider_configs_valid_provider",
        ),
        CheckConstraint(
            "is_local = (provider_code = 'ollama')",
            name="ck_llm_provider_configs_local_matches_ollama",
        ),
        CheckConstraint(
            "credential_version >= 0",
            name="ck_llm_provider_configs_non_negative_cred_ver",
        ),
        CheckConstraint(
            "(encrypted_api_key IS NULL) = (encryption_key_version IS NULL)",
            name="ck_llm_provider_configs_key_and_ver_paired",
        ),
        CheckConstraint(
            "NOT is_local OR (encrypted_api_key IS NULL AND cloud_egress_allowed = false AND credential_version = 0)",
            name="ck_llm_provider_configs_ollama_no_cloud_secret",
        ),
        Index("ix_llm_provider_configs_user_active", "user_id", "is_active"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider_code: Mapped[str] = mapped_column(String(32), nullable=False)
    config_name: Mapped[str] = mapped_column(String(64), nullable=False, default="default")
    is_local: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    endpoint_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    default_model: Mapped[str] = mapped_column(String(120), nullable=False)
    cloud_egress_allowed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    encrypted_api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    encryption_key_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    credential_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    key_fingerprint: Mapped[str | None] = mapped_column(String(16), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ResearchRun(Base, UtcTimestampMixin):
    """User-scoped AI research execution with immutable provider/model provenance."""

    __tablename__ = "research_runs"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_research_runs_id_user"),
        ForeignKeyConstraint(
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_research_runs_portfolio_user",
        ),
        ForeignKeyConstraint(
            ["provider_config_id", "user_id"],
            ["llm_provider_configs.id", "llm_provider_configs.user_id"],
            ondelete="RESTRICT",
            name="fk_research_runs_provider_config_user",
        ),
        CheckConstraint(
            "char_length(query_text) >= 1 AND char_length(query_text) <= 8000",
            name="ck_research_runs_query_text_len",
        ),
        CheckConstraint(
            "llm_provider IN ('ollama', 'gemini', 'anthropic', 'openai_compatible')",
            name="ck_research_runs_valid_provider",
        ),
        CheckConstraint(
            "status IN ('running', 'completed', 'degraded', 'failed', 'cancelled')",
            name="ck_research_runs_valid_status",
        ),
        CheckConstraint(
            "char_length(query_sha256) = 64",
            name="ck_research_runs_query_sha256_len",
        ),
        CheckConstraint(
            "recommendation_sha256 IS NULL OR char_length(recommendation_sha256) = 64",
            name="ck_research_runs_rec_sha256_len",
        ),
        CheckConstraint(
            "status = 'running' OR completed_at IS NOT NULL",
            name="ck_research_runs_terminal_has_completed_at",
        ),
        CheckConstraint(
            "execution_mode IN ('single', 'dag')",
            name="ck_research_runs_valid_execution_mode",
        ),
        Index("ix_research_runs_user_created", "user_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    portfolio_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    provider_config_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    execution_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="single", server_default=text("'single'")
    )
    llm_provider: Mapped[str] = mapped_column(String(32), nullable=False)
    llm_model: Mapped[str] = mapped_column(String(120), nullable=False)
    cloud_egress_used: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    query_text: Mapped[str] = mapped_column(Text, nullable=False)
    query_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running")
    stall_triggered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    recommendation_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EvidenceLedgerEntry(Base, UtcTimestampMixin):
    """Immutable [E<n>] evidence provenance entry bound to a user's research run."""

    __tablename__ = "evidence_ledger"
    __table_args__ = (
        UniqueConstraint(
            "research_run_id",
            "evidence_code",
            name="uq_evidence_ledger_run_code",
        ),
        ForeignKeyConstraint(
            ["research_run_id", "user_id"],
            ["research_runs.id", "research_runs.user_id"],
            ondelete="CASCADE",
            name="fk_evidence_ledger_run_user",
        ),
        CheckConstraint(
            "evidence_code ~ '^E[1-9][0-9]*$'",
            name="ck_evidence_ledger_code_format",
        ),
        CheckConstraint(
            "char_length(data_sha256) = 64",
            name="ck_evidence_ledger_data_sha256_len",
        ),
        Index("ix_evidence_ledger_run_id", "research_run_id"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    research_run_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    user_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    evidence_code: Mapped[str] = mapped_column(String(16), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(64), nullable=False)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    source_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    data_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    as_of_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class ResearchMemoryEntry(Base, UtcTimestampMixin):
    """Owner-scoped, PII-guarded persistent research memory."""

    __tablename__ = "research_memory"
    __table_args__ = (
        UniqueConstraint("user_id", "memory_key", name="uq_research_memory_user_key"),
        ForeignKeyConstraint(
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_research_memory_portfolio_user",
        ),
        ForeignKeyConstraint(
            ["source_run_id", "user_id"],
            ["research_runs.id", "research_runs.user_id"],
            ondelete="RESTRICT",
            name="fk_research_memory_run_user",
        ),
        CheckConstraint(
            "char_length(content_text) >= 1 AND char_length(content_text) <= 8000",
            name="ck_research_memory_content_len",
        ),
        CheckConstraint(
            "char_length(content_sha256) = 64",
            name="ck_research_memory_content_sha256_len",
        ),
        Index("ix_research_memory_user_updated", "user_id", "updated_at"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    portfolio_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    source_run_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    memory_key: Mapped[str] = mapped_column(String(120), nullable=False)
    content_text: Mapped[str] = mapped_column(Text, nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    tags_json: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)


class SpecialistNodeRun(Base, UtcTimestampMixin):
    """Per-node execution state and artifact provenance for a Phase C DAG research run."""

    __tablename__ = "specialist_node_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["research_run_id", "user_id"],
            ["research_runs.id", "research_runs.user_id"],
            ondelete="CASCADE",
            name="fk_specialist_node_runs_run_user",
        ),
        UniqueConstraint(
            "research_run_id",
            "agent_code",
            name="uq_specialist_node_runs_run_agent",
        ),
        CheckConstraint("tier BETWEEN 1 AND 3", name="ck_specialist_node_runs_valid_tier"),
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'degraded', 'failed', 'skipped', 'cancelled')",
            name="ck_specialist_node_runs_valid_status",
        ),
        CheckConstraint("model_calls >= 0", name="ck_specialist_node_runs_non_neg_model_calls"),
        CheckConstraint("tool_calls >= 0", name="ck_specialist_node_runs_non_neg_tool_calls"),
        CheckConstraint("latency_ms >= 0", name="ck_specialist_node_runs_non_neg_latency"),
        CheckConstraint(
            "output_sha256 IS NULL OR char_length(output_sha256) = 64",
            name="ck_specialist_node_runs_output_sha256_len",
        ),
        CheckConstraint(
            "status NOT IN ('completed', 'degraded') OR (output_json IS NOT NULL AND output_sha256 IS NOT NULL)",
            name="ck_specialist_node_runs_completed_has_output",
        ),
        CheckConstraint(
            "jsonb_typeof(depends_on_json) = 'array'",
            name="ck_specialist_node_runs_depends_on_array",
        ),
        CheckConstraint(
            "jsonb_typeof(evidence_codes_json) = 'array'",
            name="ck_specialist_node_runs_evidence_codes_array",
        ),
        CheckConstraint(
            "output_json IS NULL OR jsonb_typeof(output_json) = 'object'",
            name="ck_specialist_node_runs_output_object",
        ),
        CheckConstraint(
            "error_summary IS NULL OR char_length(error_summary) <= 2000",
            name="ck_specialist_node_runs_error_summary_len",
        ),
        CheckConstraint(
            "completed_at IS NULL OR started_at IS NULL OR completed_at >= started_at",
            name="ck_specialist_node_runs_timestamp_order",
        ),
        Index("ix_specialist_node_runs_run_status", "research_run_id", "status"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    research_run_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    user_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    agent_code: Mapped[str] = mapped_column(String(64), nullable=False)
    tier: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    depends_on_json: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    output_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    output_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    evidence_codes_json: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    model_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tool_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latency_ms: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ReviewerVerdict(Base):
    """Immutable Independent Reviewer verdict persisted separately from node execution state."""

    __tablename__ = "reviewer_verdicts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["research_run_id", "user_id"],
            ["research_runs.id", "research_runs.user_id"],
            ondelete="CASCADE",
            name="fk_reviewer_verdicts_run_user",
        ),
        UniqueConstraint("research_run_id", name="uq_reviewer_verdicts_run"),
        CheckConstraint(
            "verdict IN ('approved', 'approved_with_caveats', 'rejected_unverified')",
            name="ck_reviewer_verdicts_valid_verdict",
        ),
        CheckConstraint(
            "unverified_claims_count >= 0",
            name="ck_reviewer_verdicts_non_neg_unverified",
        ),
        CheckConstraint(
            "jsonb_typeof(mandatory_caveats_json) = 'array'",
            name="ck_reviewer_verdicts_caveats_array",
        ),
        CheckConstraint(
            "jsonb_typeof(policy_violations_json) = 'array'",
            name="ck_reviewer_verdicts_violations_array",
        ),
        CheckConstraint(
            "char_length(critique_summary) BETWEEN 1 AND 4000",
            name="ck_reviewer_verdicts_critique_len",
        ),
        CheckConstraint(
            "char_length(verdict_sha256) = 64",
            name="ck_reviewer_verdicts_sha256_len",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    research_run_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    user_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    verdict: Mapped[str] = mapped_column(String(32), nullable=False)
    unverified_claims_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mandatory_caveats_json: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    policy_violations_json: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    critique_summary: Mapped[str] = mapped_column(Text, nullable=False)
    verdict_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
