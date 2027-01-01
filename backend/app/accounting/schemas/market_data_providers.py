"""Validated capability schema for market data providers (Phase A2.1)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ProviderCapabilities(BaseModel):
    """Strict, validated provider capability declaration stored in capabilities_json."""

    model_config = ConfigDict(extra="forbid")

    supports_prices: bool = False
    supports_fx: bool = False
    supports_historical_backfill: bool = False
    supported_asset_groups: list[
        Literal["equity", "mutual_fund", "etf", "bond", "crypto", "commodity", "cash"]
    ] = Field(default_factory=list)
    supported_intervals: list[Literal["1D", "1H", "SPOT", "NAV"]] = Field(default_factory=list)
    supported_price_types: list[Literal["EOD_CLOSE", "NAV", "SPOT", "DELAYED", "MANUAL"]] = Field(
        default_factory=list
    )
    max_batch_symbols: int = Field(default=100, ge=1, le=500)
    max_lookback_days: int = Field(default=366, ge=1, le=3650)
