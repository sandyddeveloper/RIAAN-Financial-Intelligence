"""External connection metadata and data provider registry (strictly read-only)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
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


class BrokerConnection(Base, UtcTimestampMixin):
    """Read-only broker connection metadata.

    Plaintext API keys/tokens are NEVER stored in this table. ``secret_ref_encrypted``
    holds only a Fernet-encrypted reference pointer (e.g., OS keyring slot identifier).
    """

    __tablename__ = "broker_connections"
    __table_args__ = (
        CheckConstraint("access_mode = 'read_only'", name="broker_read_only_only"),
        CheckConstraint(
            "status IN ('configured', 'active', 'disabled', 'error')",
            name="valid_broker_status",
        ),
        UniqueConstraint("user_id", "broker_code", "label", name="broker_conn_user_code_label"),
        Index("ix_broker_connections_user_status", "user_id", "status"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    broker_code: Mapped[str] = mapped_column(String(40), nullable=False)
    label: Mapped[str] = mapped_column(String(80), nullable=False)
    access_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="read_only")
    capabilities: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    secret_ref_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="configured")
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class DataProvider(Base, UtcTimestampMixin):
    """Registry of market/NAV/macro/CAS data providers and their health metadata."""

    __tablename__ = "data_providers"
    __table_args__ = (
        CheckConstraint(
            "category IN ('free', 'free_trial', 'manual_import', 'unofficial', 'restricted', 'paid')",
            name="valid_provider_category",
        ),
        CheckConstraint(
            "circuit_state IN ('closed', 'open', 'half_open')",
            name="valid_circuit_state",
        ),
        CheckConstraint("rate_limit_rpm >= 0", name="non_negative_rpm"),
        CheckConstraint("consecutive_failures >= 0", name="non_negative_failures"),
        CheckConstraint("max_half_open_probes >= 1", name="positive_max_half_open_probes"),
        CheckConstraint("rate_window_count >= 0", name="non_negative_rate_window_count"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    code: Mapped[str] = mapped_column(String(48), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    category: Mapped[str] = mapped_column(String(24), nullable=False)
    base_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    requires_auth: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_read_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    rate_limit_rpm: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    circuit_state: Mapped[str] = mapped_column(String(16), nullable=False, default="closed")
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_failure_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    max_half_open_probes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    rate_window_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    rate_window_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    capabilities_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
