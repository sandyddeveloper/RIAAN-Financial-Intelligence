"""Unit tests for Stage 4 Market Data & Valuation API schemas and Decimal serialization."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from app.accounting.schemas.market_data import IngestFxRateRequest, IngestPriceRequest
from app.accounting.schemas.projections import (
    ComputeValuationRequest,
    PreviewValuationRequest,
)
from app.accounting.services.query_service import to_valuation_attribution_output
from app.accounting.services.valuation_calc import PortfolioValuationResult, ValuedHolding
from pydantic import ValidationError

pytestmark = pytest.mark.unit


def test_valuation_request_schemas_reject_extra_fields_and_naive_timestamps() -> None:
    req = ComputeValuationRequest(
        valuation_date=date(2026, 12, 24),
        as_of_ts=datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc),
        valuation_mode="daily_snapshot",
    )
    assert req.valuation_mode == "daily_snapshot"

    with pytest.raises(ValidationError):
        ComputeValuationRequest(
            valuation_date=date(2026, 12, 24),
            as_of_ts=datetime(2026, 12, 24, 15, 0),  # naive
        )

    with pytest.raises(ValidationError):
        ComputeValuationRequest(
            valuation_date=date(2026, 12, 24),
            valuation_mode="live",  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError):
        PreviewValuationRequest(
            valuation_date=date(2026, 12, 24),
            unexpected_field="nope",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        PreviewValuationRequest(
            valuation_date=date(2026, 12, 24),
            as_of_ts=datetime(2026, 12, 24, 15, 0),  # naive
        )


def test_market_data_request_schemas_reject_raw_floats_and_extra_fields() -> None:
    with pytest.raises(ValidationError):
        IngestPriceRequest(
            instrument_id=uuid4(),
            provider_code="nse_bhavcopy",
            price_date=date(2026, 12, 24),
            price_timestamp=datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
            price_type="EOD_CLOSE",
            close_price=1850.5,  # type: ignore[arg-type]
            currency="INR",
        )

    with pytest.raises(ValidationError):
        IngestFxRateRequest(
            base_currency="USD",
            quote_currency="INR",
            rate=84.25,  # type: ignore[arg-type]
            rate_date=date(2026, 12, 24),
            rate_timestamp=datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
            rate_type="REFERENCE_EOD",
            provider_code="rbi_dbie",
        )


def test_to_valuation_attribution_output_serializes_decimals_as_strings() -> None:
    h = ValuedHolding(
        account_id=uuid4(),
        instrument_id=uuid4(),
        symbol="AAPL",
        asset_group="equity",
        quantity=Decimal("2"),
        native_currency="USD",
        base_currency="INR",
        market_price_native=Decimal("200.5"),
        price_source="yfinance",
        price_type="EOD_CLOSE",
        price_date=date(2026, 12, 24),
        price_timestamp=datetime(2026, 12, 24, 21, 0, tzinfo=timezone.utc),
        is_adjusted=False,
        price_freshness="FRESH",
        fx_rate_used=Decimal("84"),
        fx_rate_type="REFERENCE_EOD",
        fx_freshness="FRESH",
        market_value_native=Decimal("401"),
        market_value_base=Decimal("33684"),
        cost_basis_base=Decimal("30000"),
        unrealized_pnl_base=Decimal("3684"),
        realized_pnl_cum_base=Decimal("0"),
        valuation_status="COMPLETE",
        warnings=(),
    )
    res = PortfolioValuationResult(
        valuation_date=date(2026, 12, 24),
        base_currency="INR",
        total_market_value=Decimal("43684"),
        valued_market_value=Decimal("33684"),
        cash_value=Decimal("10000"),
        total_invested_net=Decimal("40000"),
        total_cost_basis=Decimal("30000"),
        unrealized_pnl=Decimal("3684"),
        realized_pnl_cum=Decimal("0"),
        dividends_cum=Decimal("0"),
        fees_cum=Decimal("0"),
        taxes_cum=Decimal("0"),
        completeness_status="COMPLETE",
        missing_price_count=0,
        stale_price_count=0,
        missing_fx_count=0,
        stale_fx_count=0,
        allocation_json={"by_asset_group": {"equity": "33684.000000"}},
        warnings_json=[],
        holdings=(h,),
    )

    out = to_valuation_attribution_output(res, persisted=False)
    assert out.persisted is False
    assert out.data_category == "market_valuation"
    assert out.total_market_value == "43684.000000"
    assert out.cash_value == "10000.000000"
    assert len(out.holdings) == 1
    assert out.holdings[0].quantity == "2.000000000000"
    assert out.holdings[0].market_price_native == "200.5000000000"
    assert out.holdings[0].fx_rate_used == "84.0000000000"
    assert out.holdings[0].market_value_base == "33684.000000"
    assert out.holdings[0].unrealized_pnl_base == "3684.000000"
