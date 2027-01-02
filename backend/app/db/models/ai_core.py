"""Phase B1 RIAAN Core AI ORM models: LLM configs, research runs, evidence ledger, & memory."""

from __future__ import annotations

from datetime import datetime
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
    String,
    Text,
    UniqueConstraint,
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
