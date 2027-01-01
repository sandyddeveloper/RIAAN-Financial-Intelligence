"""Seed validated capabilities_json for nse_bhavcopy and yfinance providers (Phase A4.1).

Revision ID: 0010_equity_capabilities
Revises: 0009_amfi_mfapi_capabilities
Create Date: 2027-01-02 01:05:00+00:00
"""

from __future__ import annotations

import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0010_equity_capabilities"
down_revision: Union[str, None] = "0009_amfi_mfapi_capabilities"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NSE_CAPS = {
    "supports_prices": True,
    "supports_fx": False,
    "supports_historical_backfill": True,
    "supported_asset_groups": ["equity", "etf"],
    "supported_intervals": ["1D"],
    "supported_price_types": ["EOD_CLOSE"],
    "max_batch_symbols": 500,
    "max_lookback_days": 30,
}

_YFINANCE_CAPS = {
    "supports_prices": True,
    "supports_fx": False,
    "supports_historical_backfill": True,
    "supported_asset_groups": ["equity", "etf"],
    "supported_intervals": ["1D"],
    "supported_price_types": ["EOD_CLOSE", "DELAYED"],
    "max_batch_symbols": 100,
    "max_lookback_days": 3650,
}


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text(
            "UPDATE data_providers SET capabilities_json = CAST(:caps AS JSONB) WHERE code = 'nse_bhavcopy'"
        ),
        {"caps": json.dumps(_NSE_CAPS)},
    )
    conn.execute(
        sa.text(
            "UPDATE data_providers SET capabilities_json = CAST(:caps AS JSONB) WHERE code = 'yfinance'"
        ),
        {"caps": json.dumps(_YFINANCE_CAPS)},
    )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text(
            "UPDATE data_providers SET capabilities_json = '{}'::jsonb WHERE code IN ('nse_bhavcopy', 'yfinance')"
        )
    )
