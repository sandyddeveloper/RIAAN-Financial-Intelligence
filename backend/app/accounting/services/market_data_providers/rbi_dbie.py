"""RBI DBIE / FBIL official Indian FX reference-rate adapter (Phase A5.1)."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from app.accounting.schemas.market_data_providers import ProviderCapabilities
from app.accounting.services.market_data_providers.base import (
    NormalizedFxQuote,
    ProviderHealthReport,
)
from app.accounting.services.market_data_providers.errors import (
    ProviderDataValidationError,
    ProviderResourceNotFoundError,
    ProviderSymbolNotFoundError,
    ProviderTransientError,
)
from app.accounting.services.market_data_providers.http_client import SecureProviderHttpClient
from app.accounting.services.market_data_providers.resilience import (
    ProviderResilienceCoordinator,
)

_FBIL_REF_URL = "https://www.fbil.org.in/was/rest/refRate"

# Versioned RBI/FBIL Mumbai bank working-day calendar (2024-2026, Maharashtra NI Act).
# Uncovered dates outside [RBI_CALENDAR_START, RBI_CALENDAR_END] fail closed.
RBI_CALENDAR_VERSION = "rbi_fbil_2024_2026_v3"
RBI_CALENDAR_START = date(2024, 1, 1)
RBI_CALENDAR_END = date(2026, 12, 31)
# FBIL Nov 19, 2024 announcement: publication shifted from 13:30 IST (08:00 UTC)
# to 13:00 IST (07:30 UTC) effective January 6, 2025.
FBIL_TIME_SHIFT_EFFECTIVE_DATE = date(2025, 1, 6)

# Supported RBI/FBIL direct reference pairs: (base_currency, quote_currency) -> unit divisor
# Note: FBIL publishes JPY per 100 JPY ("100 JPY / INR"), so JPY/INR is divided by 100.
_RBI_SUPPORTED_PAIRS: dict[tuple[str, str], Decimal] = {
    ("USD", "INR"): Decimal("1"),
    ("EUR", "INR"): Decimal("1"),
    ("GBP", "INR"): Decimal("1"),
    ("JPY", "INR"): Decimal("100"),
}

_RBI_HOLIDAYS: frozenset[date] = frozenset(
    {
        # 2024 (Maharashtra NI Act / Mumbai RBI)
        date(2024, 1, 22),
        date(2024, 1, 26),
        date(2024, 2, 19),
        date(2024, 3, 8),
        date(2024, 3, 25),
        date(2024, 3, 29),
        date(2024, 4, 1),
        date(2024, 4, 9),
        date(2024, 4, 11),
        date(2024, 4, 17),
        date(2024, 5, 1),
        date(2024, 5, 23),
        date(2024, 6, 17),
        date(2024, 7, 17),
        date(2024, 8, 15),
        date(2024, 9, 18),  # Eid-e-Milad shifted from Sep 16 to Sep 18, 2024 per Maharashtra GAD
        date(2024, 10, 2),
        date(2024, 11, 1),
        date(2024, 11, 15),
        date(2024, 12, 25),
        # 2025 (Maharashtra NI Act / Mumbai RBI)
        date(2025, 2, 19),
        date(2025, 2, 26),
        date(2025, 3, 14),
        date(2025, 3, 31),
        date(2025, 4, 1),
        date(2025, 4, 10),
        date(2025, 4, 14),
        date(2025, 4, 18),
        date(2025, 5, 1),
        date(2025, 5, 12),
        date(2025, 8, 15),
        date(2025, 8, 27),
        date(2025, 9, 5),   # Id-E-Milad 2025 per Maharashtra NI Act notification (Sep 8 is working day)
        date(2025, 10, 2),
        date(2025, 10, 21),
        date(2025, 10, 22),
        date(2025, 11, 5),
        date(2025, 12, 25),
        # 2026 (Maharashtra NI Act / Mumbai RBI)
        date(2026, 1, 26),
        date(2026, 2, 19),
        date(2026, 3, 3),
        date(2026, 3, 19),
        date(2026, 3, 26),
        date(2026, 3, 31),
        date(2026, 4, 1),
        date(2026, 4, 3),
        date(2026, 4, 14),
        date(2026, 5, 1),
        date(2026, 5, 28),
        date(2026, 6, 26),
        date(2026, 8, 26),
        date(2026, 9, 14),
        date(2026, 10, 2),
        date(2026, 10, 20),
        date(2026, 11, 10),
        date(2026, 11, 24),
        date(2026, 12, 25),
    }
)


def fbil_publication_time_utc(obs_date: date) -> datetime:
    """Return FBIL reference-rate UTC publication timestamp using date-effective policy.

    - Before 2025-01-06: 13:30 IST -> 08:00 UTC
    - From 2025-01-06 onward (FBIL Nov 19, 2024 circular): 13:00 IST -> 07:30 UTC
    """
    pub_time = time(7, 30) if obs_date >= FBIL_TIME_SHIFT_EFFECTIVE_DATE else time(8, 0)
    return datetime.combine(obs_date, pub_time, tzinfo=timezone.utc)


def is_rbi_business_day(day: date) -> bool:
    """Return True if ``day`` is a scheduled RBI/FBIL reference-rate business day."""
    if not (RBI_CALENDAR_START <= day <= RBI_CALENDAR_END):
        raise ProviderDataValidationError(
            f"RBI calendar ({RBI_CALENDAR_VERSION}) covers "
            f"{RBI_CALENDAR_START.isoformat()}..{RBI_CALENDAR_END.isoformat()}; "
            f"uncovered date {day.isoformat()}."
        )
    if day.weekday() >= 5 or day in _RBI_HOLIDAYS:
        return False
    return True


def _parse_fbil_date(raw_dt: str) -> date:
    s = raw_dt.strip()
    for fmt in ("%d-%m-%Y", "%Y-%m-%d", "%d-%b-%Y"):
        try:
            return datetime.strptime(s[:11], fmt).date()
        except ValueError:
            continue
    return date.fromisoformat(s[:10])


def parse_rbi_fx_payload(
    *,
    payload: Any,
    provider_id: UUID,
    pairs: list[tuple[str, str]],
    from_date: date,
    to_date: date,
    expected_business_days: list[date],
    fetched_at: datetime,
) -> list[NormalizedFxQuote]:
    """Validate and normalize an official FBIL Reference Rate JSON payload.

    Supports FBIL's ``[{"processRunDate": "DD-MM-YYYY", "currencyPair": "USD / INR", "rate": 85.50}, ...]``
    list schema (including ``"100 JPY / INR"`` -> divided by 100).
    """
    rows = payload if isinstance(payload, list) else (
        payload.get("data") if isinstance(payload, dict) else None
    )
    if not isinstance(rows, list):
        raise ProviderDataValidationError("FBIL FX payload must be a list or object with 'data' list.")

    parsed_by_key: dict[tuple[str, str, date], Decimal] = {}
    requested_set = set(pairs)
    for entry in rows:
        if not isinstance(entry, dict):
            raise ProviderDataValidationError("FBIL FX row must be an object.")
        raw_dt = entry.get("processRunDate") or entry.get("date")
        raw_pair = entry.get("currencyPair")
        raw_val = entry.get("rate")
        if not isinstance(raw_dt, str) or not isinstance(raw_pair, str) or raw_val is None:
            raise ProviderDataValidationError(
                "FBIL FX row missing 'processRunDate', 'currencyPair', or 'rate'."
            )
        try:
            obs_dt = _parse_fbil_date(raw_dt)
        except ValueError as exc:
            raise ProviderDataValidationError(f"Malformed FBIL date: {raw_dt!r}.") from exc
        if not (from_date <= obs_dt <= to_date):
            continue

        norm_pair_str = raw_pair.upper().replace(" ", "")
        if norm_pair_str.startswith("100JPY/INR"):
            base_ccy, quote_ccy = "JPY", "INR"
        elif "/" in norm_pair_str:
            parts = norm_pair_str.split("/", 1)
            base_ccy, quote_ccy = parts[0], parts[1]
        else:
            raise ProviderDataValidationError(f"Malformed FBIL currencyPair: {raw_pair!r}.")

        if (base_ccy, quote_ccy) not in requested_set:
            continue
        divisor = _RBI_SUPPORTED_PAIRS[(base_ccy, quote_ccy)]
        if isinstance(raw_val, bool):
            raise ProviderDataValidationError(f"Invalid FBIL rate for {base_ccy}/{quote_ccy}.")
        try:
            raw_dec = Decimal(str(raw_val).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ProviderDataValidationError(
                f"Malformed FBIL Decimal for {base_ccy}/{quote_ccy}: {raw_val!r}."
            ) from exc
        if not raw_dec.is_finite() or raw_dec <= Decimal("0"):
            raise ProviderDataValidationError(
                f"Non-positive or non-finite FBIL rate for {base_ccy}/{quote_ccy}: {raw_val!r}."
            )
        norm_rate = raw_dec / divisor
        key = (base_ccy, quote_ccy, obs_dt)
        if key in parsed_by_key and parsed_by_key[key] != norm_rate:
            raise ProviderDataValidationError(
                f"Conflicting duplicate FBIL rate for {base_ccy}/{quote_ccy} on {obs_dt}."
            )
        parsed_by_key[key] = norm_rate

    # Fail closed if any expected RBI business day is missing for any requested pair
    for b_day in expected_business_days:
        for base_ccy, quote_ccy in pairs:
            if (base_ccy, quote_ccy, b_day) not in parsed_by_key:
                raise ProviderTransientError(
                    f"RBI/FBIL missing FX reference rate for {base_ccy}/{quote_ccy} on {b_day.isoformat()}.",
                    failure_category="ARCHIVE_MISSING_FOR_TRADING_DAY",
                )

    quotes: list[NormalizedFxQuote] = []
    for (base_ccy, quote_ccy, obs_dt), rate_val in sorted(parsed_by_key.items()):
        pub_ts = fbil_publication_time_utc(obs_dt)
        quotes.append(
            NormalizedFxQuote(
                base_currency=base_ccy,
                quote_currency=quote_ccy,
                provider_id=provider_id,
                rate_date=obs_dt,
                rate_timestamp=pub_ts,
                rate_type="REFERENCE_EOD",
                rate=rate_val,
                fetched_at=fetched_at,
            )
        )
    return quotes


class RbiDbieFxAdapter:
    """RBI DBIE / FBIL official Indian FX reference-rate adapter."""

    manages_own_resilience: bool = True

    def __init__(
        self,
        *,
        resilience: ProviderResilienceCoordinator,
        http_client: SecureProviderHttpClient | None = None,
        batch_timeout_seconds: float = 60.0,
    ) -> None:
        if batch_timeout_seconds <= 0:
            raise ValueError("batch_timeout_seconds must be positive.")
        self._resilience = resilience
        self._http = http_client or SecureProviderHttpClient(
            allowed_hosts=frozenset({"www.fbil.org.in", "fbil.org.in"})
        )
        self._batch_timeout_seconds = float(batch_timeout_seconds)

    @property
    def provider_code(self) -> str:
        return "rbi_dbie"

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
            max_batch_symbols=10,
            max_lookback_days=365,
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
        norm_pairs = [(b.strip().upper(), q.strip().upper()) for b, q in pairs]
        for pair in norm_pairs:
            if pair not in _RBI_SUPPORTED_PAIRS:
                raise ProviderSymbolNotFoundError(
                    f"RBI/FBIL does not directly publish FX pair {pair[0]}/{pair[1]}."
                )

        business_days: list[date] = []
        cur = from_date
        while cur <= to_date:
            if is_rbi_business_day(cur):
                business_days.append(cur)
            cur += timedelta(days=1)

        if not business_days:
            return []

        fetched_at = datetime.now(timezone.utc)
        params = {
            "fromDate": from_date.strftime("%d-%m-%Y"),
            "toDate": to_date.strftime("%d-%m-%Y"),
        }
        try:
            async with asyncio.timeout(self._batch_timeout_seconds):
                payload = await self._resilience.execute_with_retry(
                    provider_id=provider_id,
                    operation=lambda: self._http.get_json(_FBIL_REF_URL, params=params),
                )
        except TimeoutError as exc:
            raise ProviderTransientError(
                f"RBI/FBIL FX fetch exceeded deadline of {self._batch_timeout_seconds:.1f}s.",
                failure_category="BATCH_DEADLINE_EXCEEDED",
            ) from exc
        except ProviderResourceNotFoundError as exc:
            raise ProviderTransientError(
                "RBI/FBIL reference-rate feed returned 404 for expected business days.",
                status_code=404,
                failure_category="ARCHIVE_MISSING_FOR_TRADING_DAY",
            ) from exc

        return parse_rbi_fx_payload(
            payload=payload,
            provider_id=provider_id,
            pairs=norm_pairs,
            from_date=from_date,
            to_date=to_date,
            expected_business_days=business_days,
            fetched_at=fetched_at,
        )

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
