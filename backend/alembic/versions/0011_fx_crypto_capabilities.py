"""Seed validated capabilities_json for rbi_dbie, fred, and ccxt_public (Phase A5.1).

Revision ID: 0011_fx_crypto_capabilities
Revises: 0010_equity_capabilities
Create Date: 2027-01-02 02:15:00+00:00
"""

from __future__ import annotations

import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0011_fx_crypto_capabilities"
down_revision: Union[str, None] = "0010_equity_capabilities"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_RBI_CAPS = {
    "supports_prices": False,
    "supports_fx": True,
    "supports_historical_backfill": True,
    "supported_asset_groups": [],
    "supported_intervals": [],
    "supported_price_types": [],
    "max_batch_symbols": 10,
    "max_lookback_days": 365,
}

_FRED_CAPS = {
    "supports_prices": False,
    "supports_fx": True,
    "supports_historical_backfill": True,
    "supported_asset_groups": [],
    "supported_intervals": [],
    "supported_price_types": [],
    "max_batch_symbols": 20,
    "max_lookback_days": 3650,
}

_CCXT_CAPS = {
    "supports_prices": True,
    "supports_fx": False,
    "supports_historical_backfill": True,
    "supported_asset_groups": ["crypto"],
    "supported_intervals": ["1D"],
    "supported_price_types": ["EOD_CLOSE", "DELAYED"],
    "max_batch_symbols": 50,
    "max_lookback_days": 365,
}


def upgrade() -> None:
    conn = op.get_bind()
    for code, caps in (
        ("rbi_dbie", _RBI_CAPS),
        ("fred", _FRED_CAPS),
        ("ccxt_public", _CCXT_CAPS),
    ):
        conn.execute(
            sa.text(
                "UPDATE data_providers SET capabilities_json = CAST(:caps AS JSONB) WHERE code = :code"
            ),
            {"code": code, "caps": json.dumps(caps)},
        )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text(
            "UPDATE data_providers SET capabilities_json = '{}'::jsonb WHERE code IN ('rbi_dbie', 'fred', 'ccxt_public')"
        )
    )
