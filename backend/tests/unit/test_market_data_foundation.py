"""Unit tests for Stage 1 Market Data Foundation schemas and helpers."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from app.accounting.errors import InvalidFinancialValueError
from app.accounting.schemas.market_data import IngestFxRateRequest, IngestPriceRequest
from app.accounting.services.market_data_service import _derive_price_checksum, _ensure_utc
from pydantic import ValidationError

pytestmark = pytest.mark.unit


def test_ingest_price_schema_rejects_floats_bools_and_extra_fields() -> None:
    base = {
        "instrument_id": str(UUID("11111111-1111-1111-1111-111111111111")),
        "provider_code": "nse_bhavcopy",
        "price_date": "2026-12-24",
        "price_timestamp": "2026-12-24T10:00:00Z",
        "interval": "1D",
        "price_type": "EOD_CLOSE",
        "close_price": "1850.50",
        "currency": "INR",
    }
    req = IngestPriceRequest(**base)
    assert req.close_price == Decimal("1850.50")

    with pytest.raises(ValidationError):
        IngestPriceRequest(**{**base, "close_price": 1850.5})

    with pytest.raises(ValidationError):
        IngestPriceRequest(**{**base, "close_price": True})

    with pytest.raises(ValidationError):
        IngestPriceRequest(**{**base, "unexpected_field": "x"})


def test_ingest_fx_schema_supports_stablecoin_tickers_and_rejects_floats() -> None:
    req = IngestFxRateRequest(
        base_currency="USDT",
        quote_currency="USD",
        rate="1.0002000000",
        rate_date=date(2026, 12, 24),
        rate_timestamp=datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
        rate_type="SPOT",
        provider_code="ccxt_public",
    )
    assert req.base_currency == "USDT"
    assert req.rate == Decimal("1.0002000000")

    with pytest.raises(ValidationError):
        IngestFxRateRequest(
            base_currency="USD",
            quote_currency="INR",
            rate=84.5,  # type: ignore[arg-type]
            rate_date=date(2026, 12, 24),
            rate_timestamp=datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
            rate_type="REFERENCE_EOD",
            provider_code="rbi_dbie",
        )


def test_ensure_utc_and_checksum_derivation() -> None:
    with pytest.raises(InvalidFinancialValueError):
        _ensure_utc(datetime(2026, 12, 24, 10, 0), field_name="price_timestamp")

    ts = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
    d = date(2026, 12, 24)
    c1 = _derive_price_checksum(
        instrument_id=UUID("11111111-1111-1111-1111-111111111111"),
        provider_code="nse_bhavcopy",
        price_date=d,
        price_timestamp=ts,
        interval="1D",
        price_type="EOD_CLOSE",
        is_adjusted=False,
        open_price=Decimal("1840.0000000000"),
        high_price=Decimal("1860.0000000000"),
        low_price=Decimal("1830.0000000000"),
        close_price=Decimal("1850.5000000000"),
        volume=Decimal("100000.000000"),
        currency="INR",
    )
    c2 = _derive_price_checksum(
        instrument_id=UUID("11111111-1111-1111-1111-111111111111"),
        provider_code="nse_bhavcopy",
        price_date=d,
        price_timestamp=ts,
        interval="1D",
        price_type="EOD_CLOSE",
        is_adjusted=False,
        open_price=Decimal("1840.0000000000"),
        high_price=Decimal("1860.0000000000"),
        low_price=Decimal("1830.0000000000"),
        close_price=Decimal("1850.5000000000"),
        volume=Decimal("100000.000000"),
        currency="INR",
    )
    c_diff_vol = _derive_price_checksum(
        instrument_id=UUID("11111111-1111-1111-1111-111111111111"),
        provider_code="nse_bhavcopy",
        price_date=d,
        price_timestamp=ts,
        interval="1D",
        price_type="EOD_CLOSE",
        is_adjusted=False,
        open_price=Decimal("1840.0000000000"),
        high_price=Decimal("1860.0000000000"),
        low_price=Decimal("1830.0000000000"),
        close_price=Decimal("1850.5000000000"),
        volume=Decimal("200000.000000"),
        currency="INR",
    )
    c_diff_open = _derive_price_checksum(
        instrument_id=UUID("11111111-1111-1111-1111-111111111111"),
        provider_code="nse_bhavcopy",
        price_date=d,
        price_timestamp=ts,
        interval="1D",
        price_type="EOD_CLOSE",
        is_adjusted=False,
        open_price=Decimal("1845.0000000000"),
        high_price=Decimal("1860.0000000000"),
        low_price=Decimal("1830.0000000000"),
        close_price=Decimal("1850.5000000000"),
        volume=Decimal("100000.000000"),
        currency="INR",
    )
    assert len(c1) == 64
    assert c1 == c2
    assert c1 != c_diff_vol
    assert c1 != c_diff_open
