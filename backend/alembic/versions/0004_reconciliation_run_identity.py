"""Add repeatable run identity and legacy backfill marker to reconciliation_records.

Revision ID: 0004_reconciliation_run_identity
Revises: 0003_valuation_stale_fx_count
Create Date: 2026-12-31 17:15:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004_reconciliation_run_identity"
down_revision: Union[str, None] = "0003_valuation_stale_fx_count"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Step 1: Add nullable columns + non-null is_legacy_backfill with false default.
    op.add_column(
        "reconciliation_records",
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "reconciliation_records",
        sa.Column("statement_date", sa.Date(), nullable=True),
    )
    op.add_column(
        "reconciliation_records",
        sa.Column(
            "tolerance_policy_version",
            sa.String(length=16),
            nullable=True,
            server_default="v1",
        ),
    )
    op.add_column(
        "reconciliation_records",
        sa.Column("external_position_key", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "reconciliation_records",
        sa.Column("run_key_sha256", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "reconciliation_records",
        sa.Column(
            "is_legacy_backfill",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )

    # Step 2: Deterministic SQL backfill for any pre-existing legacy rows.
    op.execute(
        """
        UPDATE reconciliation_records
        SET
            is_legacy_backfill = true,
            run_id = id,
            statement_date = as_of_date,
            tolerance_policy_version = 'v1',
            run_key_sha256 = encode(
                sha256(
                    convert_to(
                        concat_ws(
                            '|',
                            user_id::text,
                            portfolio_id::text,
                            COALESCE(account_id::text, ''),
                            source_side,
                            COALESCE(import_id::text, ''),
                            as_of_date::text,
                            as_of_date::text,
                            reconciliation_scope,
                            COALESCE(instrument_id::text, ''),
                            '',
                            COALESCE(unit_or_currency, ''),
                            'v1',
                            id::text
                        ),
                        'UTF8'
                    )
                ),
                'hex'
            )
        WHERE run_id IS NULL OR run_key_sha256 IS NULL OR statement_date IS NULL
        """
    )

    # Step 3: Enforce NOT NULL constraints.
    op.alter_column("reconciliation_records", "run_id", nullable=False)
    op.alter_column("reconciliation_records", "statement_date", nullable=False)
    op.alter_column("reconciliation_records", "tolerance_policy_version", nullable=False)
    op.alter_column("reconciliation_records", "run_key_sha256", nullable=False)

    # Step 4: Constraints & indexes.
    op.create_check_constraint(
        "ck_reconciliation_records_run_key_sha256_len",
        "reconciliation_records",
        "char_length(run_key_sha256) = 64",
    )
    op.create_index("ix_recon_run_id", "reconciliation_records", ["run_id"])
    op.create_unique_constraint(
        "uq_reconciliation_records_portfolio_run_key",
        "reconciliation_records",
        ["portfolio_id", "run_key_sha256"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_reconciliation_records_portfolio_run_key",
        "reconciliation_records",
        type_="unique",
    )
    op.drop_index("ix_recon_run_id", table_name="reconciliation_records")
    op.drop_constraint(
        "ck_reconciliation_records_run_key_sha256_len",
        "reconciliation_records",
        type_="check",
    )
    op.drop_column("reconciliation_records", "is_legacy_backfill")
    op.drop_column("reconciliation_records", "run_key_sha256")
    op.drop_column("reconciliation_records", "external_position_key")
    op.drop_column("reconciliation_records", "tolerance_policy_version")
    op.drop_column("reconciliation_records", "statement_date")
    op.drop_column("reconciliation_records", "run_id")
