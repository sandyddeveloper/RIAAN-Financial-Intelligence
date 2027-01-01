"""MFAPI historical Indian mutual-fund NAV adapter with per-scheme resilience (Phase A3.1)."""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from app.accounting.schemas.market_data_providers import ProviderCapabilities
from app.accounting.services.market_data_providers.amfi import indian_market_close_utc
from app.accounting.services.market_data_providers.base import (
    NormalizedPriceQuote,
    PriceBatchResult,
    ProviderHealthReport,
    ProviderItemError,
)
from app.accounting.services.market_data_providers.errors import (
    ProviderAuthError,
    ProviderCircuitOpenError,
    ProviderCredentialDecryptionError,
    ProviderDataValidationError,
    ProviderRateLimitError,
    ProviderResourceNotFoundError,
    ProviderSsrfBlockedError,
    ProviderSymbolNotFoundError,
    ProviderTransientError,
)
from app.accounting.services.market_data_providers.http_client import SecureProviderHttpClient
from app.accounting.services.market_data_providers.resilience import (
    ProviderResilienceCoordinator,
)

_MFAPI_BASE = "https://api.mfapi.in/mf"
_AMFI_CODE_RE = re.compile(r"^\d{4,10}$")
_FATAL_TRANSIENT_CATEGORIES = frozenset(
    {"DNS_RESOLUTION_FAILED", "TLS_HANDSHAKE_FAILED", "HTTP_TRANSPORT_ERROR"}
)


def parse_mfapi_scheme_payload(
    *,
    payload: Any,
    instrument_id: UUID,
    provider_id: UUID,
    from_date: date,
    to_date: date,
    fetched_at: datetime,
) -> list[NormalizedPriceQuote]:
    """Validate and normalize an MFAPI /mf/{scheme_code} JSON payload."""
    if not isinstance(payload, dict):
        raise ProviderDataValidationError("MFAPI response payload must be a JSON object.")

    status_val = payload.get("status")
    if status_val != "SUCCESS":
        raise ProviderDataValidationError(f"MFAPI returned non-SUCCESS status: {status_val!r}.")

    meta = payload.get("meta")
    data = payload.get("data")
    if not isinstance(meta, dict) or not meta or not isinstance(data, list):
        raise ProviderSymbolNotFoundError("MFAPI response missing scheme metadata or data list.")

    by_date: dict[date, Decimal] = {}
    for entry in data:
        if not isinstance(entry, dict):
            raise ProviderDataValidationError("MFAPI data entry must be an object.")
        raw_dt = entry.get("date")
        raw_nav = entry.get("nav")
        if not isinstance(raw_dt, str) or not isinstance(raw_nav, str):
            raise ProviderDataValidationError("MFAPI entry missing string 'date' or 'nav'.")
        try:
            nav_dt = datetime.strptime(raw_dt.strip(), "%d-%m-%Y").date()
        except ValueError as exc:
            raise ProviderDataValidationError(f"Malformed MFAPI date: {raw_dt!r}.") from exc
        try:
            nav_dec = Decimal(raw_nav.strip())
        except (InvalidOperation, ValueError) as exc:
            raise ProviderDataValidationError(f"Malformed MFAPI NAV Decimal: {raw_nav!r}.") from exc
        if not nav_dec.is_finite() or nav_dec <= Decimal("0"):
            raise ProviderDataValidationError(f"Non-positive or non-finite MFAPI NAV: {raw_nav!r}.")

        if not (from_date <= nav_dt <= to_date):
            continue

        if nav_dt in by_date:
            if by_date[nav_dt] != nav_dec:
                raise ProviderDataValidationError(
                    f"Conflicting duplicate MFAPI NAV values for {nav_dt}."
                )
            continue
        by_date[nav_dt] = nav_dec

    return [
        NormalizedPriceQuote(
            instrument_id=instrument_id,
            provider_id=provider_id,
            price_date=nav_dt,
            price_timestamp=indian_market_close_utc(nav_dt),
            interval="NAV",
            price_type="NAV",
            is_adjusted=False,
            close_price=nav_dec,
            currency="INR",
            fetched_at=fetched_at,
        )
        for nav_dt, nav_dec in sorted(by_date.items())
    ]


class MfapiNavAdapter:
    """MFAPI historical mutual-fund NAV adapter with per-scheme resilience & bounded concurrency."""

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
            allowed_hosts=frozenset({"api.mfapi.in"})
        )
        self._max_concurrency = max(1, max_concurrency)
        self._batch_timeout_seconds = float(batch_timeout_seconds)

    @property
    def provider_code(self) -> str:
        return "mfapi"

    @property
    def provider_version(self) -> str:
        return "1.0.0"

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_prices=True,
            supports_fx=False,
            supports_historical_backfill=True,
            supported_asset_groups=["mutual_fund"],
            supported_intervals=["NAV"],
            supported_price_types=["NAV"],
            max_batch_symbols=100,
            max_lookback_days=3650,
        )

    async def fetch_prices_batch(
        self,
        *,
        provider_id: UUID,
        symbols: dict[UUID, str],
        from_date: date,
        to_date: date,
        api_key: str | None = None,
        fail_fast: bool = False,
    ) -> PriceBatchResult:
        sem = asyncio.Semaphore(self._max_concurrency)
        fetched_at = datetime.now(timezone.utc)
        quotes: list[NormalizedPriceQuote] = []
        item_errors: list[ProviderItemError] = []

        async def _fetch_one(inst_id: UUID, raw_code: str) -> tuple[list[NormalizedPriceQuote], ProviderItemError | None]:
            code = raw_code.strip()
            if not _AMFI_CODE_RE.fullmatch(code):
                err = ProviderDataValidationError(f"Invalid MFAPI scheme code: {code!r}.")
                if fail_fast:
                    raise err
                return [], ProviderItemError(inst_id, "INVALID_PROVIDER_PAYLOAD", str(err))

            url = f"{_MFAPI_BASE}/{code}"
            async with sem:
                try:
                    payload = await self._resilience.execute_with_retry(
                        provider_id=provider_id,
                        operation=lambda: self._http.get_json(url),
                    )
                    parsed = parse_mfapi_scheme_payload(
                        payload=payload,
                        instrument_id=inst_id,
                        provider_id=provider_id,
                        from_date=from_date,
                        to_date=to_date,
                        fetched_at=fetched_at,
                    )
                    return parsed, None
                except (
                    ProviderSsrfBlockedError,
                    ProviderAuthError,
                    ProviderCredentialDecryptionError,
                    ProviderCircuitOpenError,
                    ProviderRateLimitError,
                ):
                    # Fatal provider-wide security/auth/availability/exhausted-rate-limit errors
                    # must NEVER be downgraded to per-scheme item errors.
                    raise
                except ProviderResourceNotFoundError as exc:
                    sym_err = ProviderSymbolNotFoundError(
                        f"MFAPI scheme {code!r} not found (404)."
                    )
                    if fail_fast:
                        raise sym_err from exc
                    return [], ProviderItemError(inst_id, "SYMBOL_NOT_FOUND", str(sym_err))
                except ProviderTransientError as exc:
                    if fail_fast or exc.failure_category in _FATAL_TRANSIENT_CATEGORIES:
                        raise
                    return [], ProviderItemError(inst_id, exc.failure_category, str(exc))
                except (ProviderSymbolNotFoundError, ProviderDataValidationError) as exc:
                    if fail_fast:
                        raise
                    return [], ProviderItemError(inst_id, exc.failure_category, str(exc))

        tasks = [asyncio.create_task(_fetch_one(iid, sym)) for iid, sym in symbols.items()]
        try:
            async with asyncio.timeout(self._batch_timeout_seconds):
                results = await asyncio.gather(*tasks)
        except TimeoutError as exc:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise ProviderTransientError(
                f"MFAPI batch fetch exceeded overall deadline of {self._batch_timeout_seconds:.1f}s.",
                failure_category="BATCH_DEADLINE_EXCEEDED",
            ) from exc
        except BaseException:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        for q_list, i_err in results:
            quotes.extend(q_list)
            if i_err is not None:
                item_errors.append(i_err)

        return PriceBatchResult(quotes=quotes, item_errors=item_errors)

    async def fetch_prices(
        self,
        *,
        provider_id: UUID,
        symbols: dict[UUID, str],
        from_date: date,
        to_date: date,
        api_key: str | None = None,
    ) -> list[NormalizedPriceQuote]:
        res = await self.fetch_prices_batch(
            provider_id=provider_id,
            symbols=symbols,
            from_date=from_date,
            to_date=to_date,
            api_key=api_key,
            fail_fast=True,
        )
        return res.quotes

    async def fetch_fx_rates(self, **_kwargs):  # type: ignore[no-untyped-def]
        return []

    async def health_check(self, *, api_key: str | None = None) -> ProviderHealthReport:
        return ProviderHealthReport(
            provider_code=self.provider_code,
            is_available=True,
            circuit_state="closed",
            auth_status="not_required",
            last_success_at=None,
            last_failure_at=None,
            checked_at=datetime.now(timezone.utc),
        )
