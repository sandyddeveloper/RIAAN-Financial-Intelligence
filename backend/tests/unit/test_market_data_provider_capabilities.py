"""Unit tests for Phase A2.1 ProviderCapabilities schema."""

from __future__ import annotations

import pytest
from app.accounting.schemas.market_data_providers import ProviderCapabilities
from pydantic import ValidationError

pytestmark = pytest.mark.unit


def test_provider_capabilities_valid_defaults_and_strict_fields() -> None:
    caps = ProviderCapabilities(
        supports_prices=True,
        supports_fx=False,
        supports_historical_backfill=True,
        supported_asset_groups=["equity", "etf"],
        supported_intervals=["1D"],
        supported_price_types=["EOD_CLOSE", "DELAYED"],
        max_batch_symbols=50,
        max_lookback_days=365,
    )
    assert caps.supports_prices is True
    assert caps.max_batch_symbols == 50

    with pytest.raises(ValidationError):
        ProviderCapabilities(unknown_flag=True)  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        ProviderCapabilities(supported_intervals=["5M"])  # type: ignore[list-item]

    with pytest.raises(ValidationError):
        ProviderCapabilities(max_batch_symbols=0)
