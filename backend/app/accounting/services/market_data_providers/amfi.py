"""AMFI NAVAll.txt provider adapter (Phase A3.1)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from uuid import UUID

from app.accounting.schemas.market_data_providers import ProviderCapabilities
from app.accounting.services.market_data_providers.base import (
    NormalizedPriceQuote,
    PriceBatchResult,
    ProviderHealthReport,
    ProviderItemError,
)
from app.accounting.services.market_data_providers.errors import (
    ProviderDataValidationError,
    ProviderSymbolNotFoundError,
)
from app.accounting.services.market_data_providers.http_client import SecureProviderHttpClient

_IST = timezone(timedelta(hours=5, minutes=30), name="IST")
_AMFI_URL = "https://www.amfiindia.com/spages/navall.txt"
_AMFI_CODE_RE = re.compile(r"^\d{4,10}$")
_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}\d$")


@dataclass(frozen=True)
class _ParsedAmfiRow:
    scheme_code: str
    isin_growth: str | None
    isin_reinvest: str | None
    nav_raw: str
    date_raw: str


def indian_market_close_utc(nav_date: date) -> datetime:
    """Return the Indian market-close timestamp (15:30 Asia/Kolkata = 10:00 UTC on nav_date)."""
    return datetime.combine(nav_date, time(15, 30), tzinfo=_IST).astimezone(timezone.utc)


def _parse_amfi_nav_decimal(raw: str) -> Decimal:
    cleaned = raw.strip()
    if not cleaned or cleaned.upper() in {"N.A.", "NA", "-"}:
        raise ProviderDataValidationError(f"Unavailable AMFI NAV value: {raw!r}")
    try:
        dec = Decimal(cleaned)
    except (InvalidOperation, ValueError) as exc:
        raise ProviderDataValidationError(f"Malformed AMFI NAV Decimal: {raw!r}") from exc
    if not dec.is_finite() or dec <= Decimal("0"):
        raise ProviderDataValidationError(f"Non-positive or non-finite AMFI NAV: {raw!r}")
    return dec


def _parse_amfi_date(raw: str) -> date:
    cleaned = raw.strip()
    try:
        return datetime.strptime(cleaned, "%d-%b-%Y").date()
    except ValueError as exc:
        raise ProviderDataValidationError(f"Malformed AMFI NAV date: {raw!r}") from exc


def parse_amfi_navall_text(text: str) -> tuple[dict[str, _ParsedAmfiRow], dict[str, list[_ParsedAmfiRow]]]:
    """Parse AMFI NAVAll.txt into (by_scheme_code, by_isin) lookup maps."""
    by_code: dict[str, _ParsedAmfiRow] = {}
    by_isin: dict[str, list[_ParsedAmfiRow]] = {}

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or ";" not in stripped:
            continue
        parts = [p.strip() for p in stripped.split(";")]
        if len(parts) < 6:
            continue
        scheme_code = parts[0]
        if not _AMFI_CODE_RE.fullmatch(scheme_code):
            continue  # Header or category/AMC separator line

        isin_1 = parts[1].upper() if parts[1] and parts[1] not in {"-", "N.A."} else None
        isin_2 = parts[2].upper() if parts[2] and parts[2] not in {"-", "N.A."} else None
        row = _ParsedAmfiRow(
            scheme_code=scheme_code,
            isin_growth=isin_1,
            isin_reinvest=isin_2,
            nav_raw=parts[4],
            date_raw=parts[5],
        )
        by_code[scheme_code] = row
        for isin in {isin_1, isin_2}:
            if isin is not None:
                by_isin.setdefault(isin, []).append(row)

    return by_code, by_isin


class AmfiNavAdapter:
    """Official AMFI NAVAll.txt daily mutual-fund NAV adapter."""

    manages_own_resilience: bool = False

    def __init__(self, *, http_client: SecureProviderHttpClient | None = None) -> None:
        self._http = http_client or SecureProviderHttpClient(
            allowed_hosts=frozenset({"www.amfiindia.com"})
        )

    @property
    def provider_code(self) -> str:
        return "amfi_nav"

    @property
    def provider_version(self) -> str:
        return "1.0.0"

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_prices=True,
            supports_fx=False,
            supports_historical_backfill=False,
            supported_asset_groups=["mutual_fund"],
            supported_intervals=["NAV"],
            supported_price_types=["NAV"],
            max_batch_symbols=500,
            max_lookback_days=3,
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
        resp = await self._http.request("GET", _AMFI_URL)
        by_code, by_isin = parse_amfi_navall_text(resp.text)

        fetched_at = datetime.now(timezone.utc)
        quotes: list[NormalizedPriceQuote] = []
        item_errors: list[ProviderItemError] = []

        for inst_id, raw_sym in symbols.items():
            sym = raw_sym.strip()
            matched_row: _ParsedAmfiRow | None = None

            if _AMFI_CODE_RE.fullmatch(sym):
                matched_row = by_code.get(sym)
            elif _ISIN_RE.fullmatch(sym.upper()):
                isin_matches = by_isin.get(sym.upper(), [])
                distinct_schemes = {r.scheme_code for r in isin_matches}
                if len(distinct_schemes) > 1:
                    msg = f"Ambiguous ISIN {sym.upper()} matched multiple AMFI schemes."
                    if fail_fast:
                        raise ProviderDataValidationError(msg)
                    item_errors.append(
                        ProviderItemError(
                            instrument_id=inst_id,
                            failure_category="AMBIGUOUS_IDENTIFIER",
                            message=msg,
                        )
                    )
                    continue
                matched_row = isin_matches[0] if isin_matches else None
            else:
                msg = f"Invalid AMFI scheme code or ISIN format: {sym!r}."
                if fail_fast:
                    raise ProviderDataValidationError(msg)
                item_errors.append(
                    ProviderItemError(
                        instrument_id=inst_id,
                        failure_category="INVALID_PROVIDER_PAYLOAD",
                        message=msg,
                    )
                )
                continue

            if matched_row is None:
                msg = f"AMFI scheme {sym!r} not found in NAVAll.txt."
                if fail_fast:
                    raise ProviderSymbolNotFoundError(msg)
                item_errors.append(
                    ProviderItemError(
                        instrument_id=inst_id,
                        failure_category="SYMBOL_NOT_FOUND",
                        message=msg,
                    )
                )
                continue

            try:
                nav_val = _parse_amfi_nav_decimal(matched_row.nav_raw)
                nav_dt = _parse_amfi_date(matched_row.date_raw)
            except ProviderDataValidationError as exc:
                if fail_fast:
                    raise
                item_errors.append(
                    ProviderItemError(
                        instrument_id=inst_id,
                        failure_category="INVALID_PROVIDER_PAYLOAD",
                        message=str(exc),
                    )
                )
                continue

            # Valid scheme whose latest NAV date is outside [from_date, to_date] -> 0 observations.
            if not (from_date <= nav_dt <= to_date):
                continue

            quotes.append(
                NormalizedPriceQuote(
                    instrument_id=inst_id,
                    provider_id=provider_id,
                    price_date=nav_dt,
                    price_timestamp=indian_market_close_utc(nav_dt),
                    interval="NAV",
                    price_type="NAV",
                    is_adjusted=False,
                    close_price=nav_val,
                    currency="INR",
                    fetched_at=fetched_at,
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
