"""Strict Pydantic schemas for Stage 1 Market Data Foundation (prices & FX rates)."""

from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.accounting.schemas.common import StrictDecimal, StrictRequestModel


class IngestPriceRequest(StrictRequestModel):
    """Validated input for ingesting a single market price / NAV / spot quote."""

    instrument_id: UUID
    provider_code: str = Field(min_length=1, max_length=48)
    price_date: date
    price_timestamp: datetime
    interval: str = Field(default="1D", min_length=1, max_length=8)
    price_type: str = Field(min_length=1, max_length=16)
    is_adjusted: bool = False
    open_price: StrictDecimal | None = None
    high_price: StrictDecimal | None = None
    low_price: StrictDecimal | None = None
    close_price: StrictDecimal
    volume: StrictDecimal | None = None
    currency: str = Field(min_length=3, max_length=3)
    fetched_at: datetime | None = None
    parquet_ref: str | None = Field(default=None, max_length=255)
    checksum_sha256: str | None = Field(default=None, min_length=64, max_length=64)


class IngestFxRateRequest(StrictRequestModel):
    """Validated input for ingesting a directional FX rate (1 base_currency = rate quote_currency)."""

    base_currency: str = Field(min_length=2, max_length=10)
    quote_currency: str = Field(min_length=2, max_length=10)
    rate: StrictDecimal
    rate_date: date
    rate_timestamp: datetime
    rate_type: str = Field(min_length=1, max_length=16)
    provider_code: str = Field(min_length=1, max_length=48)
    fetched_at: datetime | None = None


class PriceHistoryOutput(BaseModel):
    """Serialized market price quote with provenance and latest-row metadata."""

    id: int
    instrument_id: UUID
    provider_id: UUID
    provider_code: str | None = None
    price_date: date
    price_timestamp: datetime
    interval: str
    price_type: str
    is_adjusted: bool
    open_price: str | None
    high_price: str | None
    low_price: str | None
    close_price: str
    volume: str | None
    currency: str
    is_latest: bool
    fetched_at: datetime
    parquet_ref: str | None
    checksum_sha256: str | None


class FxRateOutput(BaseModel):
    """Serialized directional FX rate with provenance and latest-row metadata."""

    id: int
    base_currency: str
    quote_currency: str
    rate: str
    rate_date: date
    rate_timestamp: datetime
    rate_type: str
    provider_id: UUID
    provider_code: str | None = None
    is_latest: bool
    fetched_at: datetime


class PriceIngestResponse(BaseModel):
    """Response for idempotent market price ingestion."""

    price: PriceHistoryOutput
    created: bool


class FxRateIngestResponse(BaseModel):
    """Response for idempotent FX rate ingestion."""

    fx_rate: FxRateOutput
    created: bool
