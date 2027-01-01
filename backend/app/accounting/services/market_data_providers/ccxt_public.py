"""Zero-key public crypto spot OHLCV adapter via SecureProviderHttpClient (Phase A5.1).

Uses public Binance spot klines (``/api/v3/klines``) over ``SecureProviderHttpClient``
with exact millisecond candle-close finality checks, provider-scoped symbol mapping,
and complete OHLCV + quote-currency validation. Zero API keys required.
"""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from app.accounting.schemas.market_data_providers import ProviderCapabilities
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

_BINANCE_KLINES_URL = "https://data-api.binance.vision/api/v3/klines"
_EXCHANGE_PAIR_RE = re.compile(r"^[A-Z0-9]{4,20}$")
_FATAL_TRANSIENT_CATEGORIES = frozenset(
    {"DNS_RESOLUTION_FAILED", "TLS_HANDSHAKE_FAILED", "HTTP_TRANSPORT_ERROR"}
)

# Explicit CoinGecko ID -> Binance spot symbol (no heuristic fallback for unlisted IDs)
COINGECKO_TO_BINANCE_SYMBOL: dict[str, str] = {
    "bitcoin": "BTCUSDT",
    "ethereum": "ETHUSDT",
    "solana": "SOLUSDT",
    "ripple": "XRPUSDT",
    "cardano": "ADAUSDT",
}

_KNOWN_QUOTE_SUFFIXES: tuple[str, ...] = ("USDT", "USDC", "USD", "INR", "EUR", "GBP")


def _extract_quote_currency(pair: str) -> str:
    for suffix in _KNOWN_QUOTE_SUFFIXES:
        if pair.endswith(suffix) and len(pair) > len(suffix):
            return suffix
    raise ProviderDataValidationError(
        f"Crypto pair {pair!r} does not end with a supported quote currency."
    )


def _resolve_crypto_pair(
    *,
    inst_id: UUID,
    raw_symbol: str,
    provider_symbol_overrides: dict[UUID, str],
    symbol_source: str | None = None,
) -> str:
    if inst_id in provider_symbol_overrides:
        override = provider_symbol_overrides[inst_id].strip().upper().replace("/", "").replace("-", "")
        if _EXCHANGE_PAIR_RE.fullmatch(override):
            _extract_quote_currency(override)
            return override
        raise ProviderSymbolNotFoundError(
            f"Invalid provider-scoped crypto mapping {override!r} for instrument {inst_id}."
        )
    tok = raw_symbol.strip()
    if symbol_source == "provider_mapping":
        upper = tok.upper()
        if _EXCHANGE_PAIR_RE.fullmatch(upper):
            _extract_quote_currency(upper)
            return upper
        raise ProviderSymbolNotFoundError(
            f"Invalid provider_mapping crypto symbol {raw_symbol!r} for instrument {inst_id}."
        )
    # Generic identifier fallback: ONLY allowlisted CoinGecko IDs (never arbitrary exchange strings)
    low = tok.lower()
    if (symbol_source is None or symbol_source == "coingecko_id") and low in COINGECKO_TO_BINANCE_SYMBOL:
        return COINGECKO_TO_BINANCE_SYMBOL[low]
    raise ProviderSymbolNotFoundError(
        f"Crypto symbol {raw_symbol!r} (source={symbol_source!r}) is not a valid provider mapping or allowlisted CoinGecko ID."
    )


def _to_pos_decimal(raw: Any, field_name: str) -> Decimal:
    if isinstance(raw, bool) or raw is None:
        raise ProviderDataValidationError(f"Missing crypto {field_name}.")
    try:
        val = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ProviderDataValidationError(f"Malformed crypto {field_name}: {raw!r}.") from exc
    if not val.is_finite() or val <= Decimal("0"):
        raise ProviderDataValidationError(f"Non-positive or non-finite crypto {field_name}: {raw!r}.")
    return val


def _to_nonneg_decimal(raw: Any, field_name: str) -> Decimal:
    if isinstance(raw, bool) or raw is None:
        raise ProviderDataValidationError(f"Missing crypto {field_name}.")
    try:
        val = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ProviderDataValidationError(f"Malformed crypto {field_name}: {raw!r}.") from exc
    if not val.is_finite() or val < Decimal("0"):
        raise ProviderDataValidationError(f"Negative or non-finite crypto {field_name}: {raw!r}.")
    return val


def parse_crypto_klines_payload(
    *,
    payload: Any,
    pair: str,
    instrument_id: UUID,
    provider_id: UUID,
    from_date: date,
    to_date: date,
    fetched_at: datetime,
    expected_currency: str | None = None,
    allow_usdt_as_usd: bool = False,
    allow_delayed: bool = False,
) -> list[NormalizedPriceQuote]:
    """Parse Binance 1D klines JSON into unadjusted ``NormalizedPriceQuote`` records.

    Enforces exact millisecond daily candle-close finality:
    - ``open_time_ms % 86_400_000 == 0`` (UTC midnight start)
    - ``close_time_ms == open_time_ms + 86_399_999`` (exact 24h - 1ms inclusive close)
    - ``fetched_at > candle_close_utc`` -> ``EOD_CLOSE`` at ``candle_close_utc``.
    - ``fetched_at <= candle_close_utc`` -> deferred when ``allow_delayed=False``,
      or ``DELAYED`` at ``min(fetched_at, candle_close_utc)`` when ``allow_delayed=True``.
    """
    if not isinstance(payload, list):
        raise ProviderDataValidationError("Crypto klines payload must be a JSON array.")

    raw_quote_ccy = _extract_quote_currency(pair)
    norm_ccy = "USD" if (raw_quote_ccy == "USDT" and allow_usdt_as_usd) else raw_quote_ccy
    if expected_currency is not None and norm_ccy.upper() != expected_currency.upper():
        raise ProviderDataValidationError(
            f"Crypto quote currency mismatch for {pair}: normalized {norm_ccy!r} != expected {expected_currency!r}."
        )

    by_date: dict[date, NormalizedPriceQuote] = {}
    for row in payload:
        if not isinstance(row, list) or len(row) < 7:
            raise ProviderDataValidationError("Malformed crypto kline entry (expected >= 7 elements).")
        open_ms = row[0]
        close_ms = row[6]
        if (
            isinstance(open_ms, bool)
            or isinstance(close_ms, bool)
            or not isinstance(open_ms, (int, float))
            or not isinstance(close_ms, (int, float))
        ):
            raise ProviderDataValidationError("Crypto kline open_time/close_time must be numeric ms.")
        if close_ms < open_ms:
            raise ProviderDataValidationError("Crypto kline close_time_ms < open_time_ms.")
        if int(open_ms) % 86_400_000 != 0 or int(close_ms) != int(open_ms) + 86_399_999:
            raise ProviderDataValidationError(
                f"Crypto daily kline violates exact 86,399,999ms boundary: open={open_ms}, close={close_ms}."
            )

        open_dt_utc = datetime.fromtimestamp(open_ms / 1000.0, tz=timezone.utc)
        close_dt_utc = datetime.fromtimestamp(close_ms / 1000.0, tz=timezone.utc)
        price_dt = open_dt_utc.date()
        if close_dt_utc.date() != price_dt:
            raise ProviderDataValidationError(
                f"Crypto kline close_time_ms {close_dt_utc.isoformat()} crosses UTC day boundary."
            )
        if not (from_date <= price_dt <= to_date):
            continue

        open_p = _to_pos_decimal(row[1], "open")
        high_p = _to_pos_decimal(row[2], "high")
        low_p = _to_pos_decimal(row[3], "low")
        close_p = _to_pos_decimal(row[4], "close")
        vol = _to_nonneg_decimal(row[5], "volume")

        if not (low_p <= open_p <= high_p and low_p <= close_p <= high_p):
            raise ProviderDataValidationError(
                f"OHLC invariant violated for {pair} on {price_dt}."
            )

        # Strictly require fetched_at > candle_close_utc for EOD_CLOSE finality
        if fetched_at > close_dt_utc:
            eff_type = "EOD_CLOSE"
            eff_ts = close_dt_utc
        else:
            if not allow_delayed:
                continue
            eff_type = "DELAYED"
            eff_ts = fetched_at if fetched_at <= close_dt_utc else close_dt_utc

        if price_dt in by_date:
            raise ProviderDataValidationError(f"Duplicate crypto kline for {pair} on {price_dt}.")

        by_date[price_dt] = NormalizedPriceQuote(
            instrument_id=instrument_id,
            provider_id=provider_id,
            price_date=price_dt,
            price_timestamp=eff_ts,
            interval="1D",
            price_type=eff_type,
            is_adjusted=False,
            open_price=open_p,
            high_price=high_p,
            low_price=low_p,
            close_price=close_p,
            volume=vol,
            currency=norm_ccy,
            fetched_at=fetched_at,
        )

    return [by_date[d] for d in sorted(by_date)]


class CcxtPublicCryptoAdapter:
    """Zero-key public crypto spot OHLCV adapter with millisecond finality checks."""

    manages_own_resilience: bool = True
    accepts_symbol_sources: bool = True

    def __init__(
        self,
        *,
        resilience: ProviderResilienceCoordinator,
        http_client: SecureProviderHttpClient | None = None,
        max_concurrency: int = 5,
        batch_timeout_seconds: float = 120.0,
        expected_currencies: dict[UUID, str] | None = None,
        provider_symbol_overrides: dict[UUID, str] | None = None,
        allow_usdt_as_usd: bool = False,
        allow_delayed: bool = False,
        now_provider: Any = None,
    ) -> None:
        if batch_timeout_seconds <= 0:
            raise ValueError("batch_timeout_seconds must be positive.")
        self._resilience = resilience
        self._http = http_client or SecureProviderHttpClient(
            allowed_hosts=frozenset({"data-api.binance.vision", "api.binance.com"})
        )
        self._max_concurrency = max(1, max_concurrency)
        self._batch_timeout_seconds = float(batch_timeout_seconds)
        self._expected_currencies = expected_currencies or {}
        self._provider_symbol_overrides = provider_symbol_overrides or {}
        self._allow_usdt_as_usd = allow_usdt_as_usd
        self._allow_delayed = allow_delayed
        self._now_provider = now_provider or (lambda: datetime.now(timezone.utc))

    @property
    def provider_code(self) -> str:
        return "ccxt_public"

    @property
    def provider_version(self) -> str:
        return "1.0.0"

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_prices=True,
            supports_fx=False,
            supports_historical_backfill=True,
            supported_asset_groups=["crypto"],
            supported_intervals=["1D"],
            supported_price_types=["EOD_CLOSE", "DELAYED"],
            max_batch_symbols=50,
            max_lookback_days=365,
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
        symbol_sources: dict[UUID, str] | None = None,
    ) -> PriceBatchResult:
        sem = asyncio.Semaphore(self._max_concurrency)
        fetched_at: datetime = self._now_provider()
        start_ms = int(datetime.combine(from_date, time(0, 0), tzinfo=timezone.utc).timestamp() * 1000)
        end_ms = int(
            datetime.combine(to_date + timedelta(days=1), time(0, 0), tzinfo=timezone.utc).timestamp() * 1000
        ) - 1

        async def _fetch_one(
            inst_id: UUID, raw_sym: str
        ) -> tuple[list[NormalizedPriceQuote], ProviderItemError | None]:
            try:
                pair = _resolve_crypto_pair(
                    inst_id=inst_id,
                    raw_symbol=raw_sym,
                    provider_symbol_overrides=self._provider_symbol_overrides,
                    symbol_source=(symbol_sources or {}).get(inst_id),
                )
            except ProviderSymbolNotFoundError as exc:
                if fail_fast:
                    raise
                return [], ProviderItemError(inst_id, "SYMBOL_NOT_FOUND", str(exc))

            params = {
                "symbol": pair,
                "interval": "1d",
                "startTime": str(start_ms),
                "endTime": str(end_ms),
                "limit": "1000",
            }
            async with sem:
                try:
                    payload = await self._resilience.execute_with_retry(
                        provider_id=provider_id,
                        operation=lambda: self._http.get_json(_BINANCE_KLINES_URL, params=params),
                    )
                    parsed = parse_crypto_klines_payload(
                        payload=payload,
                        pair=pair,
                        instrument_id=inst_id,
                        provider_id=provider_id,
                        from_date=from_date,
                        to_date=to_date,
                        fetched_at=fetched_at,
                        expected_currency=self._expected_currencies.get(inst_id),
                        allow_usdt_as_usd=self._allow_usdt_as_usd,
                        allow_delayed=self._allow_delayed,
                    )
                    return parsed, None
                except (
                    ProviderSsrfBlockedError,
                    ProviderAuthError,
                    ProviderCredentialDecryptionError,
                    ProviderCircuitOpenError,
                    ProviderRateLimitError,
                ):
                    raise
                except ProviderResourceNotFoundError as exc:
                    sym_err = ProviderSymbolNotFoundError(f"Crypto pair {pair!r} not found (404).")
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
                f"Crypto batch fetch exceeded deadline of {self._batch_timeout_seconds:.1f}s.",
                failure_category="BATCH_DEADLINE_EXCEEDED",
            ) from exc
        except BaseException:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        quotes: list[NormalizedPriceQuote] = []
        item_errors: list[ProviderItemError] = []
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
