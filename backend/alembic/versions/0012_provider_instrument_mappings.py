"""Add provider_instrument_mappings table for provider-scoped symbol resolution (Phase A5.1 Rev 2).

Revision ID: 0012_provider_mappings
Revises: 0011_fx_crypto_capabilities
Create Date: 2027-01-02 02:35:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012_provider_mappings"
down_revision: Union[str, None] = "0011_fx_crypto_capabilities"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "provider_instrument_mappings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "provider_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("data_providers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "instrument_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("financial_instruments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider_symbol", sa.String(length=64), nullable=False),
        sa.Column(
            "effective_from",
            sa.Date(),
            nullable=False,
            server_default=sa.text("'1900-01-01'"),
        ),
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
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
            "effective_to IS NULL OR effective_to >= effective_from",
            name="ck_provider_mappings_valid_dates",
        ),
        sa.UniqueConstraint(
            "provider_id",
            "instrument_id",
            "effective_from",
            name="uq_provider_mappings_provider_inst_from",
        ),
        sa.UniqueConstraint(
            "provider_id",
            "provider_symbol",
            "effective_from",
            name="uq_provider_mappings_provider_sym_from",
        ),
    )
    op.create_index(
        "ix_provider_mappings_lookup",
        "provider_instrument_mappings",
        ["provider_id", "instrument_id", "is_active"],
    )


def downgrade() -> None:
    op.drop_index("ix_provider_mappings_lookup", table_name="provider_instrument_mappings")
    op.drop_table("provider_instrument_mappings")
