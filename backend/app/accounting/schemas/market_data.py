"""Strict Pydantic schemas for Stage 1 Market Data Foundation (prices & FX rates)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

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


class ParquetExportRequest(StrictRequestModel):
    """Request to export a deterministic PostgreSQL market-data partition to Parquet."""

    dataset_kind: Literal["PRICES", "FX_RATES"]
    provider_code: str = Field(..., min_length=1, max_length=48)
    partition_year: int = Field(..., ge=1900, le=2200)
    instrument_id: UUID | None = None
    interval: Literal["1D", "1H", "SPOT", "NAV"] | None = None
    is_adjusted: bool = False
    base_currency: str | None = Field(default=None, min_length=3, max_length=10)
    quote_currency: str | None = Field(default=None, min_length=3, max_length=10)
    rate_type: Literal["REFERENCE_EOD", "SPOT", "MANUAL", "INVERSE_DERIVED"] | None = None

    @model_validator(mode="after")
    def _validate_partition_fields(self) -> ParquetExportRequest:
        if self.dataset_kind == "PRICES":
            if self.instrument_id is None or self.interval is None:
                raise ValueError("PRICES export requires instrument_id and interval.")
            if (
                self.base_currency is not None
                or self.quote_currency is not None
                or self.rate_type is not None
            ):
                raise ValueError(
                    "PRICES export cannot include base_currency, quote_currency, or rate_type."
                )
        else:
            if (
                self.base_currency is None
                or self.quote_currency is None
                or self.rate_type is None
            ):
                raise ValueError(
                    "FX_RATES export requires base_currency, quote_currency, and rate_type."
                )
            if self.instrument_id is not None or self.interval is not None or self.is_adjusted:
                raise ValueError(
                    "FX_RATES export cannot include instrument_id, interval, or is_adjusted=true."
                )
        return self


class ParquetCatalogEntryOutput(BaseModel):
    id: UUID
    dataset_kind: Literal["PRICES", "FX_RATES"]
    instrument_id: UUID | None
    base_currency: str | None
    quote_currency: str | None
    provider_id: UUID
    interval: str | None
    rate_type: str | None
    is_adjusted: bool
    partition_year: int
    generation_id: UUID
    relative_path: str
    file_sha256: str
    file_size_bytes: int
    row_count: int
    min_date: date
    max_date: date
    min_timestamp: datetime
    max_timestamp: datetime
    schema_version: str
    source_snapshot_at: datetime


class ParquetExportOutput(BaseModel):
    status: Literal["CREATED", "UPDATED", "UNCHANGED", "EMPTY_NO_OP"]
    row_count: int
    catalog_entry: ParquetCatalogEntryOutput | None = None


class ParquetPriceRowOutput(BaseModel):
    instrument_id: UUID
    provider_id: UUID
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
    checksum_sha256: str
    fetched_at: datetime


class ParquetFxRowOutput(BaseModel):
    base_currency: str
    quote_currency: str
    rate_date: date
    rate_timestamp: datetime
    provider_id: UUID
    rate_type: str
    rate: str
    fetched_at: datetime


class ParquetVerifyItemOutput(BaseModel):
    catalog_id: UUID
    dataset_kind: str
    partition_year: int
    generation_id: UUID
    relative_path: str
    status: Literal[
        "OK",
        "MISSING_FILE",
        "CHECKSUM_MISMATCH",
        "SCHEMA_MISMATCH",
        "ROW_COUNT_MISMATCH",
        "IDENTITY_MISMATCH",
        "IO_ERROR",
    ]
    detail: str | None = None


class ParquetVerifySummaryOutput(BaseModel):
    checked_count: int
    ok_count: int
    failed_count: int
    items: list[ParquetVerifyItemOutput]


class ParquetCleanupOutput(BaseModel):
    removed_files: int
