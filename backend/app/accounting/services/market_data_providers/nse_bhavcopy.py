"""Official NSE EOD Bhavcopy equity/ETF adapter with calendar & series policy (Phase A4.1)."""

from __future__ import annotations

import asyncio
import csv
import io
import zipfile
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
from app.accounting.services.market_data_providers.calendars import (
    is_trading_session,
    session_close_utc,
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

_IST = timezone(timedelta(hours=5, minutes=30), name="IST")
_NSE_UDIFF_SWITCH_DATE = date(2024, 7, 8)
_NSE_PUBLISH_CUTOFF_IST = time(18, 0)
_MAX_ZIP_BYTES = 50 * 1024 * 1024

# Series eligibility & deterministic priority (higher wins when same ISIN has multiple series)
_SERIES_PRIORITY: dict[str, int] = {
    "EQ": 4,
    "BE": 3,
    "SM": 2,
    "BZ": 1,
}

_FATAL_TRANSIENT_CATEGORIES = frozenset(
    {
        "DNS_RESOLUTION_FAILED",
        "TLS_HANDSHAKE_FAILED",
        "HTTP_TRANSPORT_ERROR",
        "ARCHIVE_MISSING_FOR_TRADING_DAY",
        "ARCHIVE_NOT_YET_PUBLISHED",
        "BATCH_DEADLINE_EXCEEDED",
    }
)


def _nse_bhavcopy_url(trading_date: date) -> str:
    if trading_date >= _NSE_UDIFF_SWITCH_DATE:
        ymd = trading_date.strftime("%Y%m%d")
        return f"https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{ymd}_F_0000.csv.zip"
    ddmmmyyyy = trading_date.strftime("%d%b%Y").upper()
    yyyy = trading_date.strftime("%Y")
    mmm = trading_date.strftime("%b").upper()
    return f"https://nsearchives.nseindia.com/content/historical/EQUITIES/{yyyy}/{mmm}/cm{ddmmmyyyy}bhav.csv.zip"


def _parse_pos_decimal(raw: str, field_name: str) -> Decimal:
    try:
        val = Decimal((raw or "").strip())
    except (InvalidOperation, ValueError) as exc:
        raise ProviderDataValidationError(
            f"Malformed NSE Bhavcopy {field_name}: {raw!r}."
        ) from exc
    if not val.is_finite() or val <= Decimal("0"):
        raise ProviderDataValidationError(
            f"Non-positive or non-finite NSE Bhavcopy {field_name}: {raw!r}."
        )
    return val


def _parse_nonneg_decimal(raw: str, field_name: str) -> Decimal:
    try:
        val = Decimal((raw or "").strip())
    except (InvalidOperation, ValueError) as exc:
        raise ProviderDataValidationError(
            f"Malformed NSE Bhavcopy {field_name}: {raw!r}."
        ) from exc
    if not val.is_finite() or val < Decimal("0"):
        raise ProviderDataValidationError(
            f"Negative or non-finite NSE Bhavcopy {field_name}: {raw!r}."
        )
    return val


def _extract_csv_text(raw_bytes: bytes) -> str:
    if raw_bytes[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
                if not csv_names:
                    raise ProviderDataValidationError("NSE Bhavcopy ZIP archive contains no CSV.")
                info = zf.getinfo(csv_names[0])
                if info.file_size > _MAX_ZIP_BYTES:
                    raise ProviderDataValidationError("NSE Bhavcopy CSV exceeds safety size limit.")
                data = zf.read(csv_names[0])
                return data.decode("utf-8-sig")
        except zipfile.BadZipFile as exc:
            raise ProviderDataValidationError("Corrupt NSE Bhavcopy ZIP archive.") from exc
    return raw_bytes.decode("utf-8-sig")


def parse_nse_bhavcopy_bytes(
    *,
    raw_bytes: bytes,
    trading_date: date,
    symbols: dict[UUID, str],
    provider_id: UUID,
    fetched_at: datetime,
) -> tuple[list[NormalizedPriceQuote], set[UUID]]:
    """Parse UDiFF or legacy NSE CM Bhavcopy bytes into normalized EOD quotes.

    Returns ``(quotes, matched_instrument_ids)``.
    """
    text = _extract_csv_text(raw_bytes)
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ProviderDataValidationError("NSE Bhavcopy CSV is empty or missing headers.")

    headers = {h.strip() for h in reader.fieldnames if h}
    is_udiff = {"TckrSymb", "SctySrs", "ISIN", "ClsPric"}.issubset(headers)
    is_legacy = {"SYMBOL", "SERIES", "ISIN", "CLOSE"}.issubset(headers)
    if not (is_udiff or is_legacy):
        raise ProviderDataValidationError(
            "Unrecognized NSE Bhavcopy CSV schema (expected UDiFF or Legacy CM headers)."
        )

    # Index requested symbols (case-insensitive) -> list of instrument IDs
    by_token: dict[str, list[UUID]] = {}
    for iid, raw_sym in symbols.items():
        tok = raw_sym.strip().upper()
        if tok:
            by_token.setdefault(tok, []).append(iid)

    # Track best eligible candidate per instrument_id: (series_prio, row_tuple)
    # Fail closed on duplicate rows within the same highest series.
    best_by_inst: dict[UUID, tuple[int, Decimal, Decimal, Decimal, Decimal, Decimal]] = {}
    duplicate_same_series: set[UUID] = set()

    for row in reader:
        if is_udiff:
            sym = (row.get("TckrSymb") or "").strip().upper()
            series = (row.get("SctySrs") or "").strip().upper()
            isin = (row.get("ISIN") or "").strip().upper()
            raw_o = row.get("OpnPric") or ""
            raw_h = row.get("HghPric") or ""
            raw_l = row.get("LwPric") or ""
            raw_c = row.get("ClsPric") or ""
            raw_v = row.get("TtlTradgVol") or "0"
        else:
            sym = (row.get("SYMBOL") or "").strip().upper()
            series = (row.get("SERIES") or "").strip().upper()
            isin = (row.get("ISIN") or "").strip().upper()
            raw_o = row.get("OPEN") or ""
            raw_h = row.get("HIGH") or ""
            raw_l = row.get("LOW") or ""
            raw_c = row.get("CLOSE") or ""
            raw_v = row.get("TOTTRDQTY") or "0"

        series_prio = _SERIES_PRIORITY.get(series)
        if series_prio is None:
            continue

        matched_ids: list[UUID] = []
        if sym in by_token:
            matched_ids.extend(by_token[sym])
        if isin and isin in by_token and isin != sym:
            matched_ids.extend(by_token[isin])
        if not matched_ids:
            continue

        open_p = _parse_pos_decimal(raw_o, "open")
        high_p = _parse_pos_decimal(raw_h, "high")
        low_p = _parse_pos_decimal(raw_l, "low")
        close_p = _parse_pos_decimal(raw_c, "close")
        vol = _parse_nonneg_decimal(raw_v, "volume")

        if not (low_p <= open_p <= high_p and low_p <= close_p <= high_p):
            raise ProviderDataValidationError(
                f"OHLC invariant violated for {sym} ({series}) on {trading_date}."
            )

        for iid in matched_ids:
            existing = best_by_inst.get(iid)
            if existing is None or series_prio > existing[0]:
                best_by_inst[iid] = (series_prio, open_p, high_p, low_p, close_p, vol)
                duplicate_same_series.discard(iid)
            elif series_prio == existing[0]:
                duplicate_same_series.add(iid)

    if duplicate_same_series:
        raise ProviderDataValidationError(
            f"Ambiguous duplicate NSE Bhavcopy rows in same series on {trading_date}."
        )

    close_ts = session_close_utc("NSE", trading_date)
    quotes = [
        NormalizedPriceQuote(
            instrument_id=iid,
            provider_id=provider_id,
            price_date=trading_date,
            price_timestamp=close_ts,
            interval="1D",
            price_type="EOD_CLOSE",
            is_adjusted=False,
            open_price=vals[1],
            high_price=vals[2],
            low_price=vals[3],
            close_price=vals[4],
            volume=vals[5],
            currency="INR",
            fetched_at=fetched_at,
        )
        for iid, vals in best_by_inst.items()
    ]
    return quotes, set(best_by_inst.keys())


class NseBhavcopyAdapter:
    """Official NSE EOD Bhavcopy adapter with per-date resilience and trading-calendar checks."""

    manages_own_resilience: bool = True

    def __init__(
        self,
        *,
        resilience: ProviderResilienceCoordinator,
        http_client: SecureProviderHttpClient | None = None,
        max_concurrency: int = 3,
        batch_timeout_seconds: float = 120.0,
        now_provider: Any = None,
    ) -> None:
        if batch_timeout_seconds <= 0:
            raise ValueError("batch_timeout_seconds must be positive.")
        self._resilience = resilience
        self._http = http_client or SecureProviderHttpClient(
            allowed_hosts=frozenset({"nsearchives.nseindia.com", "www.nseindia.com"})
        )
        self._max_concurrency = max(1, max_concurrency)
        self._batch_timeout_seconds = float(batch_timeout_seconds)
        self._now_provider = now_provider or (lambda: datetime.now(timezone.utc))

    @property
    def provider_code(self) -> str:
        return "nse_bhavcopy"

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
            supported_price_types=["EOD_CLOSE"],
            max_batch_symbols=500,
            max_lookback_days=30,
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
        now_utc: datetime = self._now_provider()
        now_ist = now_utc.astimezone(_IST)
        today_ist = now_ist.date()

        trading_dates: list[date] = []
        cur = from_date
        while cur <= to_date:
            if is_trading_session("NSE", cur):
                if cur == today_ist and (
                    now_utc < session_close_utc("NSE", cur)
                    or now_ist.time() < _NSE_PUBLISH_CUTOFF_IST
                ):
                    raise ProviderTransientError(
                        "NSE EOD Bhavcopy for today is not yet published.",
                        failure_category="ARCHIVE_NOT_YET_PUBLISHED",
                    )
                trading_dates.append(cur)
            cur += timedelta(days=1)

        if not trading_dates:
            return PriceBatchResult(quotes=[], item_errors=[])

        sem = asyncio.Semaphore(self._max_concurrency)
        fetched_at = now_utc

        async def _fetch_day(d: date) -> tuple[list[NormalizedPriceQuote], set[UUID]]:
            url = _nse_bhavcopy_url(d)

            async def _do_req() -> bytes:
                resp = await self._http.request(
                    "GET",
                    url,
                    headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"},
                )
                return resp.content

            async with sem:
                try:
                    raw_bytes = await self._resilience.execute_with_retry(
                        provider_id=provider_id,
                        operation=_do_req,
                    )
                except ProviderResourceNotFoundError as exc:
                    raise ProviderTransientError(
                        f"NSE Bhavcopy archive missing for confirmed trading date {d.isoformat()}.",
                        status_code=404,
                        failure_category="ARCHIVE_MISSING_FOR_TRADING_DAY",
                    ) from exc

            return parse_nse_bhavcopy_bytes(
                raw_bytes=raw_bytes,
                trading_date=d,
                symbols=symbols,
                provider_id=provider_id,
                fetched_at=fetched_at,
            )

        tasks = [asyncio.create_task(_fetch_day(d)) for d in trading_dates]
        try:
            async with asyncio.timeout(self._batch_timeout_seconds):
                day_results = await asyncio.gather(*tasks)
        except TimeoutError as exc:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise ProviderTransientError(
                f"NSE Bhavcopy batch fetch exceeded overall deadline of {self._batch_timeout_seconds:.1f}s.",
                failure_category="BATCH_DEADLINE_EXCEEDED",
            ) from exc
        except (
            ProviderSsrfBlockedError,
            ProviderAuthError,
            ProviderCredentialDecryptionError,
            ProviderCircuitOpenError,
            ProviderRateLimitError,
        ):
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        except BaseException:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        quotes: list[NormalizedPriceQuote] = []
        matched_any_day: set[UUID] = set()
        for day_quotes, day_matched in day_results:
            quotes.extend(day_quotes)
            matched_any_day.update(day_matched)

        item_errors: list[ProviderItemError] = []
        missing_ids = [iid for iid in symbols if iid not in matched_any_day]
        if missing_ids:
            if fail_fast:
                first_sym = symbols[missing_ids[0]]
                raise ProviderSymbolNotFoundError(
                    f"Symbol {first_sym!r} not found in NSE Bhavcopy."
                )
            for iid in missing_ids:
                item_errors.append(
                    ProviderItemError(
                        instrument_id=iid,
                        failure_category="SYMBOL_NOT_FOUND",
                        message=f"Symbol {symbols[iid]!r} not found in NSE Bhavcopy.",
                    )
                )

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
