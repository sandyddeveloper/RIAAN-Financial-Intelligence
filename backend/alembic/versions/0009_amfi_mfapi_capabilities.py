"""Seed validated capabilities_json for amfi_nav and mfapi providers (Phase A3.1).

Revision ID: 0009_amfi_mfapi_capabilities
Revises: 0008_market_data_provider_arch
Create Date: 2027-01-02 00:20:00+00:00
"""

from __future__ import annotations

import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0009_amfi_mfapi_capabilities"
down_revision: Union[str, None] = "0008_market_data_provider_arch"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_AMFI_CAPS = {
    "supports_prices": True,
    "supports_fx": False,
    "supports_historical_backfill": False,
    "supported_asset_groups": ["mutual_fund"],
    "supported_intervals": ["NAV"],
    "supported_price_types": ["NAV"],
    "max_batch_symbols": 500,
    "max_lookback_days": 3,
}

_MFAPI_CAPS = {
    "supports_prices": True,
    "supports_fx": False,
    "supports_historical_backfill": True,
    "supported_asset_groups": ["mutual_fund"],
    "supported_intervals": ["NAV"],
    "supported_price_types": ["NAV"],
    "max_batch_symbols": 100,
    "max_lookback_days": 3650,
}


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text(
            "UPDATE data_providers SET capabilities_json = CAST(:caps AS jsonb) WHERE code = 'amfi_nav'"
        ),
        {"caps": json.dumps(_AMFI_CAPS)},
    )
    conn.execute(
        sa.text(
            "UPDATE data_providers SET capabilities_json = CAST(:caps AS jsonb) WHERE code = 'mfapi'"
        ),
        {"caps": json.dumps(_MFAPI_CAPS)},
    )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text(
            "UPDATE data_providers SET capabilities_json = '{}'::jsonb WHERE code IN ('amfi_nav', 'mfapi')"
        )
    )
