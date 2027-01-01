"""Unofficial personal-research Yahoo Finance equity/ETF adapter (Phase A4.1).

NOTE: Classified explicitly as an unofficial, research-oriented source. Not an
exchange-authoritative or licensed redistribution feed. All outbound HTTP traffic
is routed through SecureProviderHttpClient with strict SSRF and host-allowlist guards.
"""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote
from uuid import UUID

from app.accounting.schemas.market_data_providers import ProviderCapabilities
from app.accounting.services.market_data_providers.base import (
    NormalizedPriceQuote,
    PriceBatchResult,
    ProviderHealthReport,
    ProviderItemError,
)
from app.accounting.services.market_data_providers.calendars import (
    is_trading_session,
    session_close_utc,
    session_date_from_epoch,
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

_YAHOO_CHART_BASE = "https://query1.finance.yahoo.com/v8/finance/chart"
_YAHOO_TICKER_RE = re.compile(r"^[A-Za-z0-9._\-^=]{1,32}$")
_FATAL_TRANSIENT_CATEGORIES = frozenset(
    {"DNS_RESOLUTION_FAILED", "TLS_HANDSHAKE_FAILED", "HTTP_TRANSPORT_ERROR"}
)


def _to_pos_decimal(raw: Any, field_name: str, scale: Decimal = Decimal("1")) -> Decimal:
    if isinstance(raw, bool) or raw is None:
        raise ProviderDataValidationError(f"Missing Yahoo Finance {field_name}.")
    try:
        val = Decimal(str(raw)) * scale
    except (InvalidOperation, ValueError) as exc:
        raise ProviderDataValidationError(
            f"Malformed Yahoo Finance {field_name}: {raw!r}."
        ) from exc
    if not val.is_finite() or val <= Decimal("0"):
        raise ProviderDataValidationError(
            f"Non-positive or non-finite Yahoo Finance {field_name}: {raw!r}."
        )
    return val


def _to_nonneg_decimal(raw: Any, field_name: str) -> Decimal:
    if raw is None:
        return Decimal("0")
    if isinstance(raw, bool):
        raise ProviderDataValidationError(f"Invalid Yahoo Finance {field_name}: {raw!r}.")
    try:
        val = Decimal(str(raw))
    except (InvalidOperation, ValueError) as exc:
        raise ProviderDataValidationError(
            f"Malformed Yahoo Finance {field_name}: {raw!r}."
        ) from exc
    if not val.is_finite() or val < Decimal("0"):
        raise ProviderDataValidationError(
            f"Negative or non-finite Yahoo Finance {field_name}: {raw!r}."
        )
    return val


def parse_yfinance_chart_payload(
    *,
    payload: Any,
    instrument_id: UUID,
    provider_id: UUID,
    from_date: date,
    to_date: date,
    fetched_at: datetime,
    expected_currency: str | None = None,
    allow_delayed: bool = False,
) -> list[NormalizedPriceQuote]:
    """Parse Yahoo Finance Chart v8 JSON into unadjusted ``NormalizedPriceQuote`` records.

    Strictly reads ``indicators.quote[0]`` (raw unadjusted prices) and never reads
    ``indicators.adjclose[0]``. Normalizes timestamps via exchange calendars.

    Unfinished daily candles (``fetched_at < session_close_utc``) are NEVER classified
    as ``EOD_CLOSE``: when ``allow_delayed=False`` (default) they are deferred/omitted;
    when ``allow_delayed=True`` they are emitted as ``DELAYED`` with ``price_timestamp``
    capped at ``fetched_at``.
    """
    if not isinstance(payload, dict) or "chart" not in payload:
        raise ProviderDataValidationError("Yahoo Finance payload missing 'chart' object.")

    chart = payload["chart"]
    if not isinstance(chart, dict):
        raise ProviderDataValidationError("Yahoo Finance 'chart' field must be an object.")

    chart_err = chart.get("error")
    if chart_err is not None:
        desc = str(chart_err.get("description") if isinstance(chart_err, dict) else chart_err)
        code = str(chart_err.get("code") if isinstance(chart_err, dict) else "")
        if "not found" in desc.lower() or "no data found" in desc.lower() or code.lower() == "not found":
            raise ProviderSymbolNotFoundError(f"Yahoo Finance symbol not found: {desc}")
        raise ProviderDataValidationError(f"Yahoo Finance chart error: {desc}")

    results = chart.get("result")
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        raise ProviderSymbolNotFoundError("Yahoo Finance chart returned no result.")

    res0 = results[0]
    meta = res0.get("meta")
    if not isinstance(meta, dict) or not meta:
        raise ProviderSymbolNotFoundError("Yahoo Finance chart result missing 'meta'.")

    exchange_name = str(meta.get("exchangeName") or "").strip()
    raw_currency = str(meta.get("currency") or "").strip()
    if not raw_currency:
        raise ProviderDataValidationError("Yahoo Finance metadata missing 'currency'.")

    # Explicit GBp/GBX pence normalization -> GBP (only when instrument currency is GBP)
    scale = Decimal("1")
    if raw_currency in ("GBp", "GBX"):
        if expected_currency is not None and expected_currency != "GBP":
            raise ProviderDataValidationError(
                f"Currency mismatch: provider returned {raw_currency!r}, expected {expected_currency!r}."
            )
        norm_currency = "GBP"
        scale = Decimal("0.01")
    else:
        norm_currency = raw_currency.upper()
        if expected_currency is not None and norm_currency != expected_currency.upper():
            raise ProviderDataValidationError(
                f"Currency mismatch: provider returned {norm_currency!r}, expected {expected_currency!r}."
            )

    timestamps = res0.get("timestamp")
    indicators = res0.get("indicators")
    if not timestamps:
        # Valid ticker metadata with zero bars in requested window
        return []
    if not isinstance(timestamps, list) or not isinstance(indicators, dict):
        raise ProviderDataValidationError("Yahoo Finance result missing 'timestamp' or 'indicators'.")

    quote_list = indicators.get("quote")
    if not isinstance(quote_list, list) or not quote_list or not isinstance(quote_list[0], dict):
        raise ProviderDataValidationError("Yahoo Finance indicators missing unadjusted 'quote[0]'.")

    q0 = quote_list[0]
    opens = q0.get("open") or []
    highs = q0.get("high") or []
    lows = q0.get("low") or []
    closes = q0.get("close") or []
    volumes = q0.get("volume") or []

    by_date: dict[date, NormalizedPriceQuote] = {}
    for idx, ts_val in enumerate(timestamps):
        if ts_val is None or isinstance(ts_val, bool):
            continue
        raw_c = closes[idx] if idx < len(closes) else None
        if raw_c is None:
            continue

        session_dt = session_date_from_epoch(exchange_name, ts_val)
        if not (from_date <= session_dt <= to_date):
            continue
        if not is_trading_session(exchange_name, session_dt):
            raise ProviderDataValidationError(
                f"Yahoo Finance bar date {session_dt} is not a scheduled session on {exchange_name!r}."
            )

        raw_o = opens[idx] if idx < len(opens) else None
        raw_h = highs[idx] if idx < len(highs) else None
        raw_l = lows[idx] if idx < len(lows) else None
        raw_v = volumes[idx] if idx < len(volumes) else 0

        open_p = _to_pos_decimal(raw_o, "open", scale)
        high_p = _to_pos_decimal(raw_h, "high", scale)
        low_p = _to_pos_decimal(raw_l, "low", scale)
        close_p = _to_pos_decimal(raw_c, "close", scale)
        vol = _to_nonneg_decimal(raw_v, "volume")

        if not (low_p <= open_p <= high_p and low_p <= close_p <= high_p):
            raise ProviderDataValidationError(
                f"OHLC invariant violated on {session_dt} for {exchange_name!r}."
            )

        if session_dt in by_date:
            prev = by_date[session_dt]
            if (
                prev.open_price != open_p
                or prev.high_price != high_p
                or prev.low_price != low_p
                or prev.close_price != close_p
            ):
                raise ProviderDataValidationError(
                    f"Conflicting duplicate Yahoo Finance bar for {session_dt}."
                )
            continue

        close_utc = session_close_utc(exchange_name, session_dt)
        is_completed_eod = fetched_at >= close_utc
        if not is_completed_eod:
            if not allow_delayed:
                # Defer unfinished current-session candle rather than misclassifying as EOD_CLOSE
                continue
            bar_utc = datetime.fromtimestamp(float(ts_val), tz=timezone.utc)
            eff_ts = min(bar_utc, fetched_at) if bar_utc <= fetched_at else fetched_at
            eff_price_type = "DELAYED"
        else:
            eff_ts = close_utc
            eff_price_type = "EOD_CLOSE"

        by_date[session_dt] = NormalizedPriceQuote(
            instrument_id=instrument_id,
            provider_id=provider_id,
            price_date=session_dt,
            price_timestamp=eff_ts,
            interval="1D",
            price_type=eff_price_type,
            is_adjusted=False,
            open_price=open_p,
            high_price=high_p,
            low_price=low_p,
            close_price=close_p,
            volume=vol,
            currency=norm_currency,
            fetched_at=fetched_at,
        )

    return [by_date[d] for d in sorted(by_date)]


class YfinanceEquityAdapter:
    """Unofficial Yahoo Finance Chart v8 adapter with per-symbol resilience & calendar normalization."""

    manages_own_resilience: bool = True

    def __init__(
        self,
        *,
        resilience: ProviderResilienceCoordinator,
        http_client: SecureProviderHttpClient | None = None,
        max_concurrency: int = 5,
        batch_timeout_seconds: float = 120.0,
        expected_currencies: dict[UUID, str] | None = None,
        allow_delayed: bool = False,
        now_provider: Any = None,
    ) -> None:
        if batch_timeout_seconds <= 0:
            raise ValueError("batch_timeout_seconds must be positive.")
        self._resilience = resilience
        self._http = http_client or SecureProviderHttpClient(
            allowed_hosts=frozenset({"query1.finance.yahoo.com", "query2.finance.yahoo.com"})
        )
        self._max_concurrency = max(1, max_concurrency)
        self._batch_timeout_seconds = float(batch_timeout_seconds)
        self._expected_currencies = expected_currencies or {}
        self._allow_delayed = allow_delayed
        self._now_provider = now_provider or (lambda: datetime.now(timezone.utc))

    @property
    def provider_code(self) -> str:
        return "yfinance"

    @property
    def provider_version(self) -> str:
        return "1.0.0"

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_prices=True,
            supports_fx=False,
            supports_historical_backfill=True,
            supported_asset_groups=["equity", "etf"],
            supported_intervals=["1D"],
            supported_price_types=["EOD_CLOSE", "DELAYED"],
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
        fetched_at: datetime = self._now_provider()
        period1 = int(datetime.combine(from_date - timedelta(days=1), time(0, 0), tzinfo=timezone.utc).timestamp())
        period2 = int(datetime.combine(to_date + timedelta(days=2), time(0, 0), tzinfo=timezone.utc).timestamp())

        async def _fetch_one(
            inst_id: UUID, raw_ticker: str
        ) -> tuple[list[NormalizedPriceQuote], ProviderItemError | None]:
            ticker = raw_ticker.strip()
            if not _YAHOO_TICKER_RE.fullmatch(ticker):
                err = ProviderDataValidationError(f"Invalid Yahoo ticker: {ticker!r}.")
                if fail_fast:
                    raise err
                return [], ProviderItemError(inst_id, "INVALID_PROVIDER_PAYLOAD", str(err))

            url = f"{_YAHOO_CHART_BASE}/{quote(ticker, safe='.')}"
            params = {
                "period1": str(period1),
                "period2": str(period2),
                "interval": "1d",
                "events": "history",
            }
            async with sem:
                try:
                    payload = await self._resilience.execute_with_retry(
                        provider_id=provider_id,
                        operation=lambda: self._http.get_json(
                            url,
                            params=params,
                            headers={"User-Agent": "Mozilla/5.0"},
                        ),
                    )
                    parsed = parse_yfinance_chart_payload(
                        payload=payload,
                        instrument_id=inst_id,
                        provider_id=provider_id,
                        from_date=from_date,
                        to_date=to_date,
                        fetched_at=fetched_at,
                        expected_currency=self._expected_currencies.get(inst_id),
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
                    sym_err = ProviderSymbolNotFoundError(
                        f"Yahoo Finance ticker {ticker!r} not found (404)."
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
                f"Yahoo Finance batch fetch exceeded overall deadline of {self._batch_timeout_seconds:.1f}s.",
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
