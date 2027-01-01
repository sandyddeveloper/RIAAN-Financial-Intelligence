"""Add durable tax_lot_evidence table and Sec 112A columns on tax_lots (Phase A1.2 Rev 1).

Revision ID: 0007_tax_lot_durable_evidence
Revises: 0006_fifo_tax_lots
Create Date: 2027-01-01 17:30:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007_tax_lot_durable_evidence"
down_revision: Union[str, None] = "0006_fifo_tax_lots"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "tax_lots",
        sa.Column(
            "sec_112a_eligible",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "tax_lots",
        sa.Column("sec_112a_provenance", sa.Text(), nullable=True),
    )

    op.create_table(
        "tax_lot_evidence",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("opening_txn_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "sec_112a_eligible",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("fmv_2018_01_31_base", sa.Numeric(24, 10), nullable=True),
        sa.Column("provenance_note", sa.Text(), nullable=False),
        sa.Column(
            "evidence_source",
            sa.String(length=64),
            nullable=False,
            server_default="manual_confirmation",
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
            "portfolio_id", "opening_txn_id", name="uq_tax_lot_evidence_port_txn"
        ),
        sa.ForeignKeyConstraint(
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_tax_lot_evidence_portfolio_owner",
        ),
        sa.ForeignKeyConstraint(
            ["opening_txn_id", "user_id", "portfolio_id"],
            ["transactions.id", "transactions.user_id", "transactions.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_tax_lot_evidence_txn_owner",
        ),
        sa.CheckConstraint(
            "fmv_2018_01_31_base IS NULL OR fmv_2018_01_31_base >= 0",
            name="ck_tax_lot_evidence_non_neg_fmv",
        ),
    )


def downgrade() -> None:
    op.drop_table("tax_lot_evidence")
    op.drop_column("tax_lots", "sec_112a_provenance")
    op.drop_column("tax_lots", "sec_112a_eligible")
