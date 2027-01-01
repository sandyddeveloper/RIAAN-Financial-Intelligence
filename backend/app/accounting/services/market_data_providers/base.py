"""Typed provider adapter protocol, normalized Decimal DTOs, and canonical quote digest."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Context, Decimal, InvalidOperation
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID

from pydantic import ValidationError

from app.accounting.schemas.market_data_providers import ProviderCapabilities
from app.accounting.services.market_data_providers.errors import ProviderDataValidationError

_VALID_INTERVALS = {"1D", "1H", "SPOT", "NAV"}
_VALID_PRICE_TYPES = {"EOD_CLOSE", "NAV", "SPOT", "DELAYED", "MANUAL"}


def validate_provider_capabilities(raw: dict[str, Any] | None) -> ProviderCapabilities:
    """Validate provider capability metadata via strict Pydantic schema."""
    try:
        return ProviderCapabilities.model_validate(raw or {})
    except ValidationError as exc:
        raise ProviderDataValidationError(f"Invalid provider capabilities: {exc}") from exc


def _require_decimal(value: Decimal | str | int | None, *, field_name: str) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, float):
        raise ProviderDataValidationError(f"{field_name} must be Decimal/str/int, never float.")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ProviderDataValidationError(f"Invalid Decimal for {field_name}.") from exc
    if not dec.is_finite():
        raise ProviderDataValidationError(f"{field_name} must be a finite Decimal.")
    return dec


def _require_utc(dt: datetime, *, field_name: str) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ProviderDataValidationError(f"{field_name} must be timezone-aware UTC.")
    return dt.astimezone(timezone.utc)


def _norm_dec_str(value: Decimal | None) -> str | None:
    if value is None:
        return None
    # Use a context wide enough for all significant digits so active decimal context never rounds.
    exact_ctx = Context(prec=max(1, len(value.as_tuple().digits)))
    normalized = value.normalize(exact_ctx)
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


@dataclass(frozen=True)
class NormalizedPriceQuote:
    """Normalized Decimal price/NAV quote produced by a MarketDataProviderAdapter."""

    instrument_id: UUID
    provider_id: UUID
    price_date: date
    price_timestamp: datetime
    interval: Literal["1D", "1H", "SPOT", "NAV"]
    price_type: Literal["EOD_CLOSE", "NAV", "SPOT", "DELAYED", "MANUAL"]
    is_adjusted: bool
    close_price: Decimal
    currency: str
    fetched_at: datetime
    open_price: Decimal | None = None
    high_price: Decimal | None = None
    low_price: Decimal | None = None
    volume: Decimal | None = None

    def __post_init__(self) -> None:
        if self.interval not in _VALID_INTERVALS:
            raise ProviderDataValidationError(f"Unsupported interval: {self.interval!r}")
        if self.price_type not in _VALID_PRICE_TYPES:
            raise ProviderDataValidationError(f"Unsupported price_type: {self.price_type!r}")
        if len(self.currency) != 3 or not self.currency.isalpha() or self.currency != self.currency.upper():
            raise ProviderDataValidationError(f"Invalid ISO-4217 currency: {self.currency!r}")

        utc_ts = _require_utc(self.price_timestamp, field_name="price_timestamp")
        utc_fetched = _require_utc(self.fetched_at, field_name="fetched_at")
        close_d = _require_decimal(self.close_price, field_name="close_price")
        assert close_d is not None
        open_d = _require_decimal(self.open_price, field_name="open_price")
        high_d = _require_decimal(self.high_price, field_name="high_price")
        low_d = _require_decimal(self.low_price, field_name="low_price")
        vol_d = _require_decimal(self.volume, field_name="volume")

        for name, val in [
            ("close_price", close_d),
            ("open_price", open_d),
            ("high_price", high_d),
            ("low_price", low_d),
            ("volume", vol_d),
        ]:
            if val is not None and val < Decimal("0"):
                raise ProviderDataValidationError(f"{name} must be non-negative.")

        if high_d is not None and low_d is not None and high_d < low_d:
            raise ProviderDataValidationError("high_price must be >= low_price.")

        for name, px in [("open_price", open_d), ("close_price", close_d)]:
            if px is not None:
                if low_d is not None and px < low_d:
                    raise ProviderDataValidationError(f"{name} must be >= low_price.")
                if high_d is not None and px > high_d:
                    raise ProviderDataValidationError(f"{name} must be <= high_price.")

        object.__setattr__(self, "price_timestamp", utc_ts)
        object.__setattr__(self, "fetched_at", utc_fetched)
        object.__setattr__(self, "close_price", close_d)
        object.__setattr__(self, "open_price", open_d)
        object.__setattr__(self, "high_price", high_d)
        object.__setattr__(self, "low_price", low_d)
        object.__setattr__(self, "volume", vol_d)

    def canonical_sha256(self) -> str:
        """Compute canonical SHA-256 digest of the normalized quote fields."""
        return compute_quote_payload_sha256(
            instrument_id=self.instrument_id,
            provider_id=self.provider_id,
            price_timestamp=self.price_timestamp,
            interval=self.interval,
            is_adjusted=self.is_adjusted,
            price_type=self.price_type,
            open_price=self.open_price,
            high_price=self.high_price,
            low_price=self.low_price,
            close_price=self.close_price,
            volume=self.volume,
            currency=self.currency,
        )


def compute_quote_payload_sha256(
    *,
    instrument_id: UUID,
    provider_id: UUID,
    price_timestamp: datetime,
    interval: str,
    is_adjusted: bool,
    price_type: str,
    open_price: Decimal | None,
    high_price: Decimal | None,
    low_price: Decimal | None,
    close_price: Decimal,
    volume: Decimal | None,
    currency: str,
) -> str:
    """Compute deterministic canonical SHA-256 digest for PriceHistory tie-breaking."""
    utc_ts = _require_utc(price_timestamp, field_name="price_timestamp")
    payload = {
        "instrument_id": str(instrument_id),
        "provider_id": str(provider_id),
        "price_timestamp": utc_ts.isoformat(),
        "interval": interval,
        "is_adjusted": bool(is_adjusted),
        "price_type": price_type,
        "open_price": _norm_dec_str(open_price),
        "high_price": _norm_dec_str(high_price),
        "low_price": _norm_dec_str(low_price),
        "close_price": _norm_dec_str(close_price),
        "volume": _norm_dec_str(volume),
        "currency": currency.upper(),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class NormalizedFxQuote:
    """Normalized Decimal FX rate quote produced by a MarketDataProviderAdapter."""

    base_currency: str
    quote_currency: str
    rate: Decimal
    rate_date: date
    rate_timestamp: datetime
    rate_type: str
    provider_id: UUID
    fetched_at: datetime

    def __post_init__(self) -> None:
        for name, ccy in [("base_currency", self.base_currency), ("quote_currency", self.quote_currency)]:
            if len(ccy) != 3 or not ccy.isalpha() or ccy != ccy.upper():
                raise ProviderDataValidationError(f"Invalid ISO-4217 {name}: {ccy!r}")
        rate_d = _require_decimal(self.rate, field_name="rate")
        assert rate_d is not None
        if rate_d <= Decimal("0"):
            raise ProviderDataValidationError("FX rate must be > 0.")
        utc_ts = _require_utc(self.rate_timestamp, field_name="rate_timestamp")
        utc_fetched = _require_utc(self.fetched_at, field_name="fetched_at")

        object.__setattr__(self, "rate", rate_d)
        object.__setattr__(self, "rate_timestamp", utc_ts)
        object.__setattr__(self, "fetched_at", utc_fetched)


@dataclass(frozen=True)
class ProviderHealthReport:
    """Provider availability & freshness snapshot."""

    provider_code: str
    is_available: bool
    circuit_state: Literal["closed", "open", "half_open"]
    auth_status: str
    last_success_at: datetime | None
    last_failure_at: datetime | None
    checked_at: datetime


@dataclass(frozen=True)
class ProviderItemError:
    """Per-instrument non-fatal item error returned by a batch-capable adapter."""

    instrument_id: UUID
    failure_category: str
    message: str


@dataclass(frozen=True)
class PriceBatchResult:
    """Structured batch outcome distinguishing ingested quotes from per-instrument errors."""

    quotes: list[NormalizedPriceQuote]
    item_errors: list[ProviderItemError] = field(default_factory=list)


@runtime_checkable
class MarketDataProviderAdapter(Protocol):
    """Unified typed contract implemented by all Phase A3-A5 market data adapters."""

    @property
    def provider_code(self) -> str: ...

    @property
    def provider_version(self) -> str: ...

    def capabilities(self) -> ProviderCapabilities: ...

    async def fetch_prices(
        self,
        *,
        provider_id: UUID,
        symbols: dict[UUID, str],
        from_date: date,
        to_date: date,
        api_key: str | None = None,
    ) -> list[NormalizedPriceQuote]: ...

    async def fetch_fx_rates(
        self,
        *,
        provider_id: UUID,
        pairs: list[tuple[str, str]],
        from_date: date,
        to_date: date,
        api_key: str | None = None,
    ) -> list[NormalizedFxQuote]: ...

    async def health_check(self, *, api_key: str | None = None) -> ProviderHealthReport: ...
