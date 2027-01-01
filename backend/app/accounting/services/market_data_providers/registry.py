"""In-memory adapter registry for registered market data providers (Phase A2.4)."""

from __future__ import annotations

from app.accounting.services.market_data_providers.base import MarketDataProviderAdapter


class MarketDataAdapterRegistry:
    """Maps provider_code -> MarketDataProviderAdapter instance."""

    def __init__(self) -> None:
        self._adapters: dict[str, MarketDataProviderAdapter] = {}

    def register(self, adapter: MarketDataProviderAdapter) -> None:
        code = adapter.provider_code.strip().lower()
        if not code:
            raise ValueError("Adapter provider_code must be non-empty.")
        self._adapters[code] = adapter

    def get(self, provider_code: str) -> MarketDataProviderAdapter | None:
        return self._adapters.get(provider_code.strip().lower())

    def list_codes(self) -> list[str]:
        return sorted(self._adapters.keys())
