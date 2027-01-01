"""FRED (Federal Reserve Economic Data) FX reference adapter (Phase A5.1).

NOTE: FRED requires ``api_key`` as an outbound HTTPS query parameter. All logs,
exception messages, and persisted audit summaries redact it via ``redact_url_secrets``.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from app.accounting.schemas.market_data_providers import ProviderCapabilities
from app.accounting.services.market_data_providers.base import (
    NormalizedFxQuote,
    ProviderHealthReport,
)
from app.accounting.services.market_data_providers.errors import (
    ProviderAuthError,
    ProviderDataValidationError,
    ProviderResourceNotFoundError,
    ProviderSymbolNotFoundError,
    ProviderTransientError,
)
from app.accounting.services.market_data_providers.http_client import SecureProviderHttpClient
from app.accounting.services.market_data_providers.resilience import (
    ProviderResilienceCoordinator,
)

_FRED_OBS_URL = "https://api.stlouisfed.org/fred/series/observations"

# Explicit, canonical (base_currency, quote_currency) -> FRED series_id
# Every FRED series below quotes units of quote_currency per 1 unit of base_currency.
FRED_PAIR_SERIES: dict[tuple[str, str], str] = {
    ("USD", "INR"): "DEXINUS",
    ("EUR", "USD"): "DEXUSEU",
    ("GBP", "USD"): "DEXUSUK",
    ("USD", "JPY"): "DEXJPUS",
}


def parse_fred_series_observations(
    *,
    payload: Any,
    base_currency: str,
    quote_currency: str,
    provider_id: UUID,
    from_date: date,
    to_date: date,
    fetched_at: datetime,
) -> list[NormalizedFxQuote]:
    """Parse FRED ``series/observations`` JSON with conservative ``23:59:59 UTC`` cutoffs."""
    if not isinstance(payload, dict) or not isinstance(payload.get("observations"), list):
        raise ProviderDataValidationError("FRED payload missing 'observations' list.")

    by_date: dict[date, Decimal] = {}
    for obs in payload["observations"]:
        if not isinstance(obs, dict):
            raise ProviderDataValidationError("FRED observation entry must be an object.")
        raw_dt = obs.get("date")
        raw_val = obs.get("value")
        if not isinstance(raw_dt, str) or not isinstance(raw_val, str):
            raise ProviderDataValidationError("FRED observation missing string 'date' or 'value'.")
        try:
            obs_dt = date.fromisoformat(raw_dt.strip())
        except ValueError as exc:
            raise ProviderDataValidationError(f"Malformed FRED date: {raw_dt!r}.") from exc
        if not (from_date <= obs_dt <= to_date):
            continue

        val_str = raw_val.strip()
        if val_str == ".":
            # FRED encodes US bank holidays / missing observations as "."
            continue

        try:
            rate_dec = Decimal(val_str)
        except (InvalidOperation, ValueError) as exc:
            raise ProviderDataValidationError(f"Malformed FRED rate Decimal: {val_str!r}.") from exc
        if not rate_dec.is_finite() or rate_dec <= Decimal("0"):
            raise ProviderDataValidationError(f"Non-positive or non-finite FRED rate: {val_str!r}.")

        if obs_dt in by_date and by_date[obs_dt] != rate_dec:
            raise ProviderDataValidationError(
                f"Conflicting duplicate FRED observation for {base_currency}/{quote_currency} on {obs_dt}."
            )
        by_date[obs_dt] = rate_dec

    return [
        NormalizedFxQuote(
            base_currency=base_currency,
            quote_currency=quote_currency,
            provider_id=provider_id,
            rate_date=obs_dt,
            # Conservative end-of-observation-day UTC availability cutoff
            rate_timestamp=datetime.combine(obs_dt, time(23, 59, 59), tzinfo=timezone.utc),
            rate_type="REFERENCE_EOD",
            rate=rate_dec,
            fetched_at=fetched_at,
        )
        for obs_dt, rate_dec in sorted(by_date.items())
    ]


class FredFxAdapter:
    """FRED FX adapter with BYOK credential enforcement, per-series resilience & deadline."""

    manages_own_resilience: bool = True

    def __init__(
        self,
        *,
        resilience: ProviderResilienceCoordinator,
        http_client: SecureProviderHttpClient | None = None,
        max_concurrency: int = 5,
        batch_timeout_seconds: float = 120.0,
    ) -> None:
        if batch_timeout_seconds <= 0:
            raise ValueError("batch_timeout_seconds must be positive.")
        self._resilience = resilience
        self._http = http_client or SecureProviderHttpClient(
            allowed_hosts=frozenset({"api.stlouisfed.org"})
        )
        self._max_concurrency = max(1, max_concurrency)
        self._batch_timeout_seconds = float(batch_timeout_seconds)

    @property
    def provider_code(self) -> str:
        return "fred"

    @property
    def provider_version(self) -> str:
        return "1.0.0"

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_prices=False,
            supports_fx=True,
            supports_historical_backfill=True,
            supported_asset_groups=[],
            supported_intervals=[],
            supported_price_types=[],
            max_batch_symbols=20,
            max_lookback_days=3650,
        )

    async def fetch_prices(self, **_kwargs):  # type: ignore[no-untyped-def]
        return []

    async def fetch_fx_rates(
        self,
        *,
        provider_id: UUID,
        pairs: list[tuple[str, str]],
        from_date: date,
        to_date: date,
        api_key: str | None = None,
    ) -> list[NormalizedFxQuote]:
        if not api_key or not api_key.strip():
            raise ProviderAuthError("FRED API key is required.")
        clean_key = api_key.strip()

        norm_pairs = [(b.strip().upper(), q.strip().upper()) for b, q in pairs]
        for pair in norm_pairs:
            if pair not in FRED_PAIR_SERIES:
                raise ProviderSymbolNotFoundError(
                    f"Unsupported FRED FX pair {pair[0]}/{pair[1]}."
                )

        sem = asyncio.Semaphore(self._max_concurrency)
        fetched_at = datetime.now(timezone.utc)

        async def _fetch_pair(base_ccy: str, quote_ccy: str) -> list[NormalizedFxQuote]:
            series_id = FRED_PAIR_SERIES[(base_ccy, quote_ccy)]
            params = {
                "series_id": series_id,
                "api_key": clean_key,
                "file_type": "json",
                "observation_start": from_date.isoformat(),
                "observation_end": to_date.isoformat(),
            }
            async with sem:
                try:
                    payload = await self._resilience.execute_with_retry(
                        provider_id=provider_id,
                        operation=lambda: self._http.get_json(_FRED_OBS_URL, params=params),
                    )
                except ProviderResourceNotFoundError as exc:
                    raise ProviderSymbolNotFoundError(
                        f"FRED series {series_id!r} not found (404)."
                    ) from exc

            return parse_fred_series_observations(
                payload=payload,
                base_currency=base_ccy,
                quote_currency=quote_ccy,
                provider_id=provider_id,
                from_date=from_date,
                to_date=to_date,
                fetched_at=fetched_at,
            )

        tasks = [asyncio.create_task(_fetch_pair(b, q)) for b, q in norm_pairs]
        try:
            async with asyncio.timeout(self._batch_timeout_seconds):
                per_pair = await asyncio.gather(*tasks)
        except TimeoutError as exc:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise ProviderTransientError(
                f"FRED FX batch exceeded deadline of {self._batch_timeout_seconds:.1f}s.",
                failure_category="BATCH_DEADLINE_EXCEEDED",
            ) from exc
        except BaseException:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        results: list[NormalizedFxQuote] = []
        for q_list in per_pair:
            results.extend(q_list)
        return results

    async def health_check(self, *, api_key: str | None = None) -> ProviderHealthReport:
        return ProviderHealthReport(
            provider_code=self.provider_code,
            is_available=True,
            circuit_state="closed",
            auth_status="configured" if api_key else "missing",
            last_success_at=None,
            last_failure_at=None,
            checked_at=datetime.now(timezone.utc),
        )
