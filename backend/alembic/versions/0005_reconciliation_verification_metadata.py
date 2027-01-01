"""Persist reconciliation verification metadata on reconciliation_records.

Revision ID: 0005_recon_verification_meta
Revises: 0004_reconciliation_run_identity
Create Date: 2027-01-01 16:05:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005_recon_verification_meta"
down_revision: Union[str, None] = "0004_reconciliation_run_identity"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "reconciliation_records",
        sa.Column("methodology_difference", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "reconciliation_records",
        sa.Column("fx_status", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "reconciliation_records",
        sa.Column("folio_verification_status", sa.String(length=16), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("reconciliation_records", "folio_verification_status")
    op.drop_column("reconciliation_records", "fx_status")
    op.drop_column("reconciliation_records", "methodology_difference")
