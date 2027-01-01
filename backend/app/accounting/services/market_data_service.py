"""Stage 1 Market Data Foundation service: validation, provenance, and idempotent ingestion."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.decimal_ctx import (
    PRICE_QUANT,
    QTY_QUANT,
    RATE_QUANT,
    format_exact_decimal,
    quantize_price,
    quantize_qty,
    quantize_rate,
)
from app.accounting.errors import (
    CurrencyMismatchError,
    InvalidFinancialValueError,
)
from app.accounting.repositories.containers import InstrumentRepository
from app.accounting.repositories.market_data import MarketDataRepository
from app.accounting.schemas.market_data import (
    FxRateOutput,
    IngestFxRateRequest,
    IngestPriceRequest,
    PriceHistoryOutput,
)
from app.accounting.services.market_data_providers.base import compute_quote_payload_sha256
from app.accounting.types import validate_fx_currency_code, validate_iso_currency
from app.core.exceptions import NotFoundError
from app.db.models.accounting import CurrencyExchangeRate, PriceHistory
from app.db.models.connections import DataProvider

_VALID_INTERVALS = frozenset({"1D", "1H", "SPOT", "NAV"})
_VALID_PRICE_TYPES = frozenset({"EOD_CLOSE", "NAV", "SPOT", "DELAYED", "MANUAL"})
_VALID_EXTERNAL_FX_RATE_TYPES = frozenset({"REFERENCE_EOD", "SPOT", "MANUAL"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _ensure_utc(dt: datetime, *, field_name: str) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise InvalidFinancialValueError(f"{field_name} must be timezone-aware.")
    return dt.astimezone(timezone.utc)


def _derive_price_checksum(
    *,
    instrument_id: UUID,
    provider_code: str,
    price_date: date,
    price_timestamp: datetime,
    interval: str,
    price_type: str,
    is_adjusted: bool,
    open_price: Decimal | None,
    high_price: Decimal | None,
    low_price: Decimal | None,
    close_price: Decimal,
    volume: Decimal | None,
    currency: str,
) -> str:
    payload = {
        "instrument_id": str(instrument_id),
        "provider_code": provider_code,
        "price_date": price_date.isoformat(),
        "price_timestamp": price_timestamp.isoformat(),
        "interval": interval,
        "price_type": price_type,
        "is_adjusted": is_adjusted,
        "open_price": format_exact_decimal(open_price, PRICE_QUANT) if open_price is not None else None,
        "high_price": format_exact_decimal(high_price, PRICE_QUANT) if high_price is not None else None,
        "low_price": format_exact_decimal(low_price, PRICE_QUANT) if low_price is not None else None,
        "close_price": format_exact_decimal(close_price, PRICE_QUANT),
        "volume": format_exact_decimal(volume, QTY_QUANT) if volume is not None else None,
        "currency": currency,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _to_price_output(row: PriceHistory, *, provider_code: str | None = None) -> PriceHistoryOutput:
    return PriceHistoryOutput(
        id=row.id,
        instrument_id=row.instrument_id,
        provider_id=row.provider_id,
        provider_code=provider_code,
        price_date=row.price_date,
        price_timestamp=row.price_timestamp,
        interval=row.interval,
        price_type=row.price_type,
        is_adjusted=row.is_adjusted,
        open_price=(
            format_exact_decimal(row.open_price, PRICE_QUANT)
            if row.open_price is not None
            else None
        ),
        high_price=(
            format_exact_decimal(row.high_price, PRICE_QUANT)
            if row.high_price is not None
            else None
        ),
        low_price=(
            format_exact_decimal(row.low_price, PRICE_QUANT)
            if row.low_price is not None
            else None
        ),
        close_price=format_exact_decimal(row.close_price, PRICE_QUANT),
        volume=(
            format_exact_decimal(row.volume, QTY_QUANT)
            if row.volume is not None
            else None
        ),
        currency=row.currency,
        is_latest=row.is_latest,
        fetched_at=row.fetched_at,
        parquet_ref=row.parquet_ref,
        checksum_sha256=row.checksum_sha256,
    )


def _to_fx_output(
    row: CurrencyExchangeRate, *, provider_code: str | None = None
) -> FxRateOutput:
    return FxRateOutput(
        id=row.id,
        base_currency=row.base_currency,
        quote_currency=row.quote_currency,
        rate=format_exact_decimal(row.rate, RATE_QUANT),
        rate_date=row.rate_date,
        rate_timestamp=row.rate_timestamp,
        rate_type=row.rate_type,
        provider_id=row.provider_id,
        provider_code=provider_code,
        is_latest=row.is_latest,
        fetched_at=row.fetched_at,
    )


class MarketDataService:
    """Validates and ingests market prices and directional FX rates with provenance."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._repo = MarketDataRepository(db)
        self._inst_repo = InstrumentRepository(db)

    async def _require_enabled_provider(self, *, code: str) -> DataProvider:
        norm_code = code.strip()
        provider = await self._repo.get_provider_by_code(code=norm_code)
        if provider is None:
            raise NotFoundError(f"DataProvider {norm_code!r} not found.")
        if not provider.is_enabled:
            raise InvalidFinancialValueError(f"DataProvider {norm_code!r} is disabled.")
        if provider.circuit_state == "open":
            raise InvalidFinancialValueError(
                f"DataProvider {norm_code!r} circuit breaker is open."
            )
        return provider

    async def ingest_price(self, *, req: IngestPriceRequest) -> tuple[PriceHistoryOutput, bool]:
        """Validate, normalize, and idempotently ingest a single price quote."""
        out, status = await self.ingest_price_with_status(req=req)
        return out, status == "inserted"

    async def ingest_price_with_status(
        self, *, req: IngestPriceRequest
    ) -> tuple[PriceHistoryOutput, Literal["inserted", "updated", "skipped"]]:
        """Validate, normalize, and upsert a single price quote, returning operation status."""
        inst = await self._inst_repo.get_by_id(instrument_id=req.instrument_id)
        if inst is None or not inst.is_active:
            raise NotFoundError(f"FinancialInstrument {req.instrument_id} not found or inactive.")

        currency = validate_iso_currency(req.currency, field_name="currency")
        if currency != inst.currency:
            raise CurrencyMismatchError(
                f"Price currency {currency} does not match instrument currency {inst.currency}."
            )

        if req.interval not in _VALID_INTERVALS:
            raise InvalidFinancialValueError(f"Unsupported interval {req.interval!r}.")
        if req.price_type not in _VALID_PRICE_TYPES:
            raise InvalidFinancialValueError(f"Unsupported price_type {req.price_type!r}.")

        provider = await self._require_enabled_provider(code=req.provider_code)
        price_ts = _ensure_utc(req.price_timestamp, field_name="price_timestamp")
        fetched_at = (
            _ensure_utc(req.fetched_at, field_name="fetched_at")
            if req.fetched_at is not None
            else datetime.now(timezone.utc)
        )

        close_dec = quantize_price(req.close_price, field_name="close_price")
        if close_dec < Decimal("0"):
            raise InvalidFinancialValueError("close_price must be non-negative.")

        open_dec = (
            quantize_price(req.open_price, field_name="open_price")
            if req.open_price is not None
            else None
        )
        high_dec = (
            quantize_price(req.high_price, field_name="high_price")
            if req.high_price is not None
            else None
        )
        low_dec = (
            quantize_price(req.low_price, field_name="low_price")
            if req.low_price is not None
            else None
        )
        for label, val in (("open_price", open_dec), ("high_price", high_dec), ("low_price", low_dec)):
            if val is not None and val < Decimal("0"):
                raise InvalidFinancialValueError(f"{label} must be non-negative.")
        if high_dec is not None and low_dec is not None and high_dec < low_dec:
            raise InvalidFinancialValueError("high_price cannot be less than low_price.")
        if high_dec is not None and open_dec is not None and high_dec < open_dec:
            raise InvalidFinancialValueError("high_price cannot be less than open_price.")
        if high_dec is not None and high_dec < close_dec:
            raise InvalidFinancialValueError("high_price cannot be less than close_price.")
        if low_dec is not None and open_dec is not None and low_dec > open_dec:
            raise InvalidFinancialValueError("low_price cannot exceed open_price.")
        if low_dec is not None and low_dec > close_dec:
            raise InvalidFinancialValueError("low_price cannot exceed close_price.")

        vol_dec = (
            quantize_qty(req.volume, field_name="volume") if req.volume is not None else None
        )
        if vol_dec is not None and vol_dec < Decimal("0"):
            raise InvalidFinancialValueError("volume must be non-negative.")

        # Always compute canonical SHA-256 over normalized quote fields (never trust caller digest).
        checksum = compute_quote_payload_sha256(
            instrument_id=inst.id,
            provider_id=provider.id,
            price_timestamp=price_ts,
            interval=req.interval,
            is_adjusted=req.is_adjusted,
            price_type=req.price_type,
            open_price=open_dec,
            high_price=high_dec,
            low_price=low_dec,
            close_price=close_dec,
            volume=vol_dec,
            currency=currency,
        )

        row = PriceHistory(
            instrument_id=inst.id,
            provider_id=provider.id,
            price_date=req.price_date,
            price_timestamp=price_ts,
            interval=req.interval,
            price_type=req.price_type,
            is_adjusted=req.is_adjusted,
            open_price=open_dec,
            high_price=high_dec,
            low_price=low_dec,
            close_price=close_dec,
            volume=vol_dec,
            currency=currency,
            is_latest=False,
            fetched_at=fetched_at,
            parquet_ref=req.parquet_ref,
            checksum_sha256=checksum,
        )
        saved, op_status = await self._repo.upsert_price_with_status(row)
        if op_status != "skipped":
            await self._repo.touch_provider_last_success(
                provider_id=provider.id, fetched_at=fetched_at
            )
        await self._db.flush()
        return _to_price_output(saved, provider_code=provider.code), op_status

    async def ingest_fx_rate(self, *, req: IngestFxRateRequest) -> tuple[FxRateOutput, bool]:
        """Validate and idempotently ingest a directional FX rate (1 base = rate quote)."""
        base_ccy = validate_fx_currency_code(req.base_currency, field_name="base_currency")
        quote_ccy = validate_fx_currency_code(req.quote_currency, field_name="quote_currency")
        if base_ccy == quote_ccy:
            raise InvalidFinancialValueError("base_currency and quote_currency must differ.")
        if req.rate_type not in _VALID_EXTERNAL_FX_RATE_TYPES:
            raise InvalidFinancialValueError(
                f"rate_type must be one of {sorted(_VALID_EXTERNAL_FX_RATE_TYPES)}; got {req.rate_type!r}."
            )

        rate_dec = quantize_rate(req.rate, field_name="rate")
        if rate_dec <= Decimal("0"):
            raise InvalidFinancialValueError("FX rate must be strictly positive.")

        provider = await self._require_enabled_provider(code=req.provider_code)
        rate_ts = _ensure_utc(req.rate_timestamp, field_name="rate_timestamp")
        fetched_at = (
            _ensure_utc(req.fetched_at, field_name="fetched_at")
            if req.fetched_at is not None
            else datetime.now(timezone.utc)
        )

        row = CurrencyExchangeRate(
            base_currency=base_ccy,
            quote_currency=quote_ccy,
            rate=rate_dec,
            rate_date=req.rate_date,
            rate_timestamp=rate_ts,
            rate_type=req.rate_type,
            provider_id=provider.id,
            is_latest=False,
            fetched_at=fetched_at,
        )
        saved, created = await self._repo.upsert_fx_rate(row)
        await self._repo.touch_provider_last_success(
            provider_id=provider.id, fetched_at=fetched_at
        )
        await self._db.flush()
        return _to_fx_output(saved, provider_code=provider.code), created
