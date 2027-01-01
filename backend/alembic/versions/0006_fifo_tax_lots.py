"""Add FIFO tax_lots, tax_lot_disposals, and tax_lot_rebuild_runs tables (Phase A1.1 Rev 1).

Revision ID: 0006_fifo_tax_lots
Revises: 0005_recon_verification_meta
Create Date: 2027-01-01 17:00:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006_fifo_tax_lots"
down_revision: Union[str, None] = "0005_recon_verification_meta"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_ca_apps_id_owner",
        "corporate_action_applications",
        ["id", "user_id", "portfolio_id"],
    )

    op.create_table(
        "tax_lot_rebuild_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tax_rule_version", sa.String(length=32), nullable=False),
        sa.Column("jurisdiction", sa.String(length=8), nullable=False, server_default="IN"),
        sa.Column("trigger_reason", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("lot_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("disposal_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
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
            "id", "user_id", "portfolio_id", name="uq_tax_lot_rebuild_runs_id_owner"
        ),
        sa.ForeignKeyConstraint(
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_tax_lot_rebuild_runs_portfolio_owner",
        ),
        sa.CheckConstraint(
            "status IN ('RUNNING', 'COMPLETED', 'FAILED')",
            name="ck_tax_lot_rebuild_runs_valid_status",
        ),
        sa.CheckConstraint("lot_count >= 0", name="ck_tax_lot_rebuild_runs_non_neg_lots"),
        sa.CheckConstraint(
            "disposal_count >= 0", name="ck_tax_lot_rebuild_runs_non_neg_disposals"
        ),
    )
    op.create_index(
        "ix_tax_lot_rebuild_runs_portfolio",
        "tax_lot_rebuild_runs",
        ["user_id", "portfolio_id", "computed_at"],
    )

    op.create_table(
        "tax_lots",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("folio_key", sa.String(length=64), nullable=False, server_default=""),
        sa.Column(
            "instrument_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("financial_instruments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("opening_txn_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("source_ca_app_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("rebuild_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("lot_origin", sa.String(length=24), nullable=False),
        sa.Column("acquired_date", sa.Date(), nullable=False),
        sa.Column("holding_period_start_date", sa.Date(), nullable=False),
        sa.Column("original_qty", sa.Numeric(28, 12), nullable=False),
        sa.Column("remaining_qty", sa.Numeric(28, 12), nullable=False),
        sa.Column("unit_cost_native", sa.Numeric(24, 10), nullable=False),
        sa.Column("unit_cost_base", sa.Numeric(24, 10), nullable=False),
        sa.Column("fmv_2018_01_31_base", sa.Numeric(24, 10), nullable=True),
        sa.Column("tax_rule_version", sa.String(length=32), nullable=False),
        sa.Column("jurisdiction", sa.String(length=8), nullable=False, server_default="IN"),
        sa.Column("is_closed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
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
        sa.UniqueConstraint("id", "user_id", "portfolio_id", name="uq_tax_lots_id_owner"),
        sa.ForeignKeyConstraint(
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_tax_lots_portfolio_owner",
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "user_id", "portfolio_id"],
            ["accounts.id", "accounts.user_id", "accounts.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_tax_lots_account_owner",
        ),
        sa.ForeignKeyConstraint(
            ["opening_txn_id", "user_id", "portfolio_id"],
            ["transactions.id", "transactions.user_id", "transactions.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_tax_lots_opening_txn_owner",
        ),
        sa.ForeignKeyConstraint(
            ["source_ca_app_id", "user_id", "portfolio_id"],
            [
                "corporate_action_applications.id",
                "corporate_action_applications.user_id",
                "corporate_action_applications.portfolio_id",
            ],
            ondelete="RESTRICT",
            name="fk_tax_lots_ca_app_owner",
        ),
        sa.ForeignKeyConstraint(
            ["rebuild_run_id", "user_id", "portfolio_id"],
            [
                "tax_lot_rebuild_runs.id",
                "tax_lot_rebuild_runs.user_id",
                "tax_lot_rebuild_runs.portfolio_id",
            ],
            ondelete="RESTRICT",
            name="fk_tax_lots_rebuild_run_owner",
        ),
        sa.CheckConstraint(
            "lot_origin IN ("
            "'BUY', 'BONUS', 'SPLIT', 'DEMERGER', 'REINVESTMENT', "
            "'TRANSFER_IN', 'RIGHTS', 'MERGER')",
            name="ck_tax_lots_valid_origin",
        ),
        sa.CheckConstraint("original_qty > 0", name="ck_tax_lots_pos_orig_qty"),
        sa.CheckConstraint(
            "remaining_qty >= 0 AND remaining_qty <= original_qty",
            name="ck_tax_lots_valid_rem_qty",
        ),
        sa.CheckConstraint("unit_cost_native >= 0", name="ck_tax_lots_non_neg_cost_native"),
        sa.CheckConstraint("unit_cost_base >= 0", name="ck_tax_lots_non_neg_cost_base"),
        sa.CheckConstraint(
            "fmv_2018_01_31_base IS NULL OR fmv_2018_01_31_base >= 0",
            name="ck_tax_lots_non_neg_fmv",
        ),
        sa.CheckConstraint(
            "opening_txn_id IS NOT NULL OR source_ca_app_id IS NOT NULL",
            name="ck_tax_lots_source_present",
        ),
    )
    op.create_index(
        "ix_tax_lots_fifo_lookup",
        "tax_lots",
        ["portfolio_id", "account_id", "folio_key", "instrument_id", "is_closed", "acquired_date"],
    )

    op.create_table(
        "tax_lot_disposals",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tax_lot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("disposal_txn_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("source_ca_app_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("rebuild_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("disposed_date", sa.Date(), nullable=False),
        sa.Column("disposed_qty", sa.Numeric(28, 12), nullable=False),
        sa.Column("proceeds_base", sa.Numeric(24, 6), nullable=False),
        sa.Column("cost_basis_base", sa.Numeric(24, 6), nullable=False),
        sa.Column("realized_gain_base", sa.Numeric(24, 6), nullable=False),
        sa.Column("holding_days", sa.Integer(), nullable=False),
        sa.Column("term_classification", sa.String(length=16), nullable=False),
        sa.Column("tax_rule_version", sa.String(length=32), nullable=False),
        sa.Column("jurisdiction", sa.String(length=8), nullable=False, server_default="IN"),
        sa.Column(
            "grandfathering_applied",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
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
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_tax_lot_disposals_portfolio_owner",
        ),
        sa.ForeignKeyConstraint(
            ["tax_lot_id", "user_id", "portfolio_id"],
            ["tax_lots.id", "tax_lots.user_id", "tax_lots.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_tax_lot_disposals_lot_owner",
        ),
        sa.ForeignKeyConstraint(
            ["disposal_txn_id", "user_id", "portfolio_id"],
            ["transactions.id", "transactions.user_id", "transactions.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_tax_lot_disposals_txn_owner",
        ),
        sa.ForeignKeyConstraint(
            ["source_ca_app_id", "user_id", "portfolio_id"],
            [
                "corporate_action_applications.id",
                "corporate_action_applications.user_id",
                "corporate_action_applications.portfolio_id",
            ],
            ondelete="RESTRICT",
            name="fk_tax_lot_disposals_ca_app_owner",
        ),
        sa.ForeignKeyConstraint(
            ["rebuild_run_id", "user_id", "portfolio_id"],
            [
                "tax_lot_rebuild_runs.id",
                "tax_lot_rebuild_runs.user_id",
                "tax_lot_rebuild_runs.portfolio_id",
            ],
            ondelete="RESTRICT",
            name="fk_tax_lot_disposals_rebuild_run_owner",
        ),
        sa.CheckConstraint("disposed_qty > 0", name="ck_tax_lot_disposals_pos_qty"),
        sa.CheckConstraint("cost_basis_base >= 0", name="ck_tax_lot_disposals_non_neg_cost"),
        sa.CheckConstraint("holding_days >= 0", name="ck_tax_lot_disposals_non_neg_days"),
        sa.CheckConstraint(
            "term_classification IN ('STCG', 'LTCG', 'VDA_FLAT', 'UNKNOWN')",
            name="ck_tax_lot_disposals_valid_term",
        ),
        sa.CheckConstraint(
            "disposal_txn_id IS NOT NULL OR source_ca_app_id IS NOT NULL",
            name="ck_tax_lot_disposals_source_present",
        ),
    )
    op.create_index(
        "ix_tax_lot_disposals_portfolio_date",
        "tax_lot_disposals",
        ["user_id", "portfolio_id", "disposed_date", "term_classification"],
    )


def downgrade() -> None:
    op.drop_index("ix_tax_lot_disposals_portfolio_date", table_name="tax_lot_disposals")
    op.drop_table("tax_lot_disposals")
    op.drop_index("ix_tax_lots_fifo_lookup", table_name="tax_lots")
    op.drop_table("tax_lots")
    op.drop_index("ix_tax_lot_rebuild_runs_portfolio", table_name="tax_lot_rebuild_runs")
    op.drop_table("tax_lot_rebuild_runs")
    op.drop_constraint(
        "uq_ca_apps_id_owner", "corporate_action_applications", type_="unique"
    )
