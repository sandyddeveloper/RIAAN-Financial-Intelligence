"""Add stale_fx_count to portfolio_valuations (Market Valuation Stage 2).

Revision ID: 0003_valuation_stale_fx_count
Revises: 0002_accounting_core
Create Date: 2026-12-29 16:42:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003_valuation_stale_fx_count"
down_revision: Union[str, None] = "0002_accounting_core"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "portfolio_valuations",
        sa.Column("stale_fx_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_check_constraint(
        "ck_portfolio_valuations_non_negative_stale_fx_count",
        "portfolio_valuations",
        "stale_fx_count >= 0",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_portfolio_valuations_non_negative_stale_fx_count",
        "portfolio_valuations",
        type_="check",
    )
    op.drop_column("portfolio_valuations", "stale_fx_count")
