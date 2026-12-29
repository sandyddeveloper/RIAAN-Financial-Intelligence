"""Unit tests for Stage 2 pure Decimal Historical Valuation Calculation engine."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from app.accounting.errors import InvalidFinancialValueError
from app.accounting.services.valuation_calc import (
    FxCandidate,
    HoldingInput,
    PriceCandidate,
    aggregate_portfolio_valuation,
    classify_fx_freshness,
    classify_price_freshness,
    resolve_fx_rate,
    value_holding,
)

pytestmark = pytest.mark.unit

_ACC_ID = UUID("11111111-1111-1111-1111-111111111111")
_INST_ID = UUID("22222222-2222-2222-2222-222222222222")


def test_adjusted_prices_are_forbidden_in_valuation() -> None:
    cand = PriceCandidate(
        instrument_id=_INST_ID,
        provider_code="nse_bhavcopy",
        price_date=date(2026, 12, 24),
        price_timestamp=datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
        price_type="EOD_CLOSE",
        close_price=Decimal("1000"),
        currency="INR",
        is_adjusted=True,
    )
    with pytest.raises(InvalidFinancialValueError):
        classify_price_freshness(
            valuation_basis="market_close",
            candidate=cand,
            valuation_date=date(2026, 12, 24),
            as_of_ts=datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc),
        )


def test_spot_cadence_uses_explicit_valuation_mode() -> None:
    cand = PriceCandidate(
        instrument_id=_INST_ID,
        provider_code="ccxt_public",
        price_date=date(2026, 12, 24),
        price_timestamp=datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
        price_type="SPOT",
        close_price=Decimal("90000"),
        currency="USD",
        is_adjusted=False,
    )
    # 12 hours old: FRESH in daily_snapshot, STALE in live.
    as_of = datetime(2026, 12, 24, 22, 0, tzinfo=timezone.utc)
    assert (
        classify_price_freshness(
            valuation_basis="spot_24x7",
            candidate=cand,
            valuation_date=date(2026, 12, 24),
            as_of_ts=as_of,
            valuation_mode="daily_snapshot",
        )
        == "FRESH"
    )
    assert (
        classify_price_freshness(
            valuation_basis="spot_24x7",
            candidate=cand,
            valuation_date=date(2026, 12, 24),
            as_of_ts=as_of,
            valuation_mode="live",
        )
        == "STALE"
    )


def test_fx_freshness_weekends_inverse_and_currency_identity() -> None:
    # Friday 2026-12-18 rate evaluated on Monday 2026-12-21 = 1 business day -> FRESH.
    fri_fx = FxCandidate(
        base_currency="USD",
        quote_currency="INR",
        rate=Decimal("84.0000000000"),
        rate_date=date(2026, 12, 18),
        rate_timestamp=datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc),
        rate_type="REFERENCE_EOD",
        provider_code="rbi_dbie",
    )
    assert (
        classify_fx_freshness(
            candidate=fri_fx,
            valuation_date=date(2026, 12, 21),
            as_of_ts=datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc),
        )
        == "FRESH"
    )

    # 6 calendar days old (4+ business days) -> within 7-day lookup window, but STALE!
    old_fx = FxCandidate(
        base_currency="INR",
        quote_currency="USD",
        rate=Decimal("0.0125000000"),
        rate_date=date(2026, 12, 15),
        rate_timestamp=datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc),
        rate_type="REFERENCE_EOD",
        provider_code="rbi_dbie",
    )
    inv = resolve_fx_rate(
        from_currency="USD",
        to_currency="INR",
        direct=None,
        inverse=old_fx,
        valuation_date=date(2026, 12, 21),
        as_of_ts=datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc),
    )
    assert inv.rate_type == "INVERSE_DERIVED"
    assert inv.rate_used == Decimal("80.0000000000")
    assert inv.freshness == "STALE"
    assert inv.warning is not None and inv.warning["code"] == "STALE_FX_RATE"


def test_stale_fx_makes_portfolio_estimated_and_closed_positions_keep_realized_pnl() -> None:
    holding = HoldingInput(
        account_id=_ACC_ID,
        instrument_id=_INST_ID,
        symbol="AAPL",
        asset_group="equity",
        valuation_basis="market_close",
        native_currency="USD",
        quantity=Decimal("10"),
        cost_basis_native=Decimal("1000"),
        cost_basis_base=Decimal("84000"),
        realized_pnl_cum_base=Decimal("5000"),
    )
    fresh_px = PriceCandidate(
        instrument_id=_INST_ID,
        provider_code="yfinance",
        price_date=date(2026, 12, 21),
        price_timestamp=datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc),
        price_type="EOD_CLOSE",
        close_price=Decimal("120"),
        currency="USD",
    )
    stale_fx = FxCandidate(
        base_currency="USD",
        quote_currency="INR",
        rate=Decimal("85.0000000000"),
        rate_date=date(2026, 12, 15),
        rate_timestamp=datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc),
        rate_type="REFERENCE_EOD",
        provider_code="rbi_dbie",
    )
    vh = value_holding(
        holding=holding,
        base_currency="INR",
        price_candidate=fresh_px,
        direct_fx=stale_fx,
        inverse_fx=None,
        valuation_date=date(2026, 12, 21),
        as_of_ts=datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc),
    )
    assert vh.valuation_status == "ESTIMATED"
    assert vh.market_value_base == Decimal("102000.000000")
    assert vh.unrealized_pnl_base == Decimal("18000.000000")

    agg = aggregate_portfolio_valuation(
        valuation_date=date(2026, 12, 21),
        base_currency="INR",
        valued_holdings=(vh,),
        closed_realized_pnl_base=Decimal("12500.000000"),
        cash_balances={"INR": Decimal("10000.000000")},
        cash_fx_by_currency={
            "INR": resolve_fx_rate(
                from_currency="INR",
                to_currency="INR",
                direct=None,
                inverse=None,
                valuation_date=date(2026, 12, 21),
                as_of_ts=datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc),
            )
        },
        total_invested_net=Decimal("100000.000000"),
        dividends_cum=Decimal("500.000000"),
        fees_cum=Decimal("100.000000"),
        taxes_cum=Decimal("50.000000"),
    )
    assert agg.completeness_status == "ESTIMATED"
    assert agg.stale_fx_count == 1
    assert agg.stale_price_count == 0
    assert agg.realized_pnl_cum == Decimal("17500.000000")
    assert agg.total_market_value == Decimal("112000.000000")


def test_missing_price_produces_incomplete_with_no_fabricated_total() -> None:
    holding = HoldingInput(
        account_id=_ACC_ID,
        instrument_id=_INST_ID,
        symbol="INFY",
        asset_group="equity",
        valuation_basis="market_close",
        native_currency="INR",
        quantity=Decimal("10"),
        cost_basis_native=Decimal("15000"),
        cost_basis_base=Decimal("15000"),
        realized_pnl_cum_base=Decimal("0"),
    )
    vh = value_holding(
        holding=holding,
        base_currency="INR",
        price_candidate=None,
        direct_fx=None,
        inverse_fx=None,
        valuation_date=date(2026, 12, 21),
        as_of_ts=datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc),
    )
    assert vh.valuation_status == "INCOMPLETE"
    assert vh.market_price_native is None
    assert vh.market_value_base is None
    agg = aggregate_portfolio_valuation(
        valuation_date=date(2026, 12, 21),
        base_currency="INR",
        valued_holdings=(vh,),
        closed_realized_pnl_base=Decimal("0"),
        cash_balances={},
        cash_fx_by_currency={},
        total_invested_net=Decimal("15000"),
        dividends_cum=Decimal("0"),
        fees_cum=Decimal("0"),
        taxes_cum=Decimal("0"),
    )
    assert agg.completeness_status == "INCOMPLETE"
    assert agg.missing_price_count == 1
    assert agg.total_market_value is None
    assert agg.unrealized_pnl is None


def test_future_dated_spot_quotes_are_missing_in_both_modes() -> None:
    future_px = PriceCandidate(
        instrument_id=_INST_ID,
        provider_code="ccxt_public",
        price_date=date(2026, 12, 25),
        price_timestamp=datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc),
        price_type="SPOT",
        close_price=Decimal("91000"),
        currency="USD",
    )
    future_fx = FxCandidate(
        base_currency="USD",
        quote_currency="INR",
        rate=Decimal("85"),
        rate_date=date(2026, 12, 25),
        rate_timestamp=datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc),
        rate_type="SPOT",
        provider_code="ccxt_public",
    )
    as_of = datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc)
    for mode in ("daily_snapshot", "live"):
        assert (
            classify_price_freshness(
                valuation_basis="spot_24x7",
                candidate=future_px,
                valuation_date=date(2026, 12, 24),
                as_of_ts=as_of,
                valuation_mode=mode,
            )
            == "MISSING"
        )
        assert (
            classify_fx_freshness(
                candidate=future_fx,
                valuation_date=date(2026, 12, 24),
                as_of_ts=as_of,
                valuation_mode=mode,
            )
            == "MISSING"
        )


def test_candidate_identity_mismatches_are_rejected() -> None:
    holding = HoldingInput(
        account_id=_ACC_ID,
        instrument_id=_INST_ID,
        symbol="AAPL",
        asset_group="equity",
        valuation_basis="market_close",
        native_currency="USD",
        quantity=Decimal("10"),
        cost_basis_native=Decimal("1000"),
        cost_basis_base=Decimal("84000"),
        realized_pnl_cum_base=Decimal("0"),
    )
    as_of = datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc)

    # Wrong instrument_id
    with pytest.raises(InvalidFinancialValueError):
        value_holding(
            holding=holding,
            base_currency="INR",
            price_candidate=PriceCandidate(
                instrument_id=_ACC_ID,
                provider_code="yfinance",
                price_date=date(2026, 12, 24),
                price_timestamp=as_of,
                price_type="EOD_CLOSE",
                close_price=Decimal("120"),
                currency="USD",
            ),
            direct_fx=None,
            inverse_fx=None,
            valuation_date=date(2026, 12, 24),
            as_of_ts=as_of,
        )

    # Wrong price currency
    with pytest.raises(InvalidFinancialValueError):
        value_holding(
            holding=holding,
            base_currency="INR",
            price_candidate=PriceCandidate(
                instrument_id=_INST_ID,
                provider_code="yfinance",
                price_date=date(2026, 12, 24),
                price_timestamp=as_of,
                price_type="EOD_CLOSE",
                close_price=Decimal("120"),
                currency="INR",
            ),
            direct_fx=None,
            inverse_fx=None,
            valuation_date=date(2026, 12, 24),
            as_of_ts=as_of,
        )

    # Wrong direct FX pair
    with pytest.raises(InvalidFinancialValueError):
        resolve_fx_rate(
            from_currency="USD",
            to_currency="INR",
            direct=FxCandidate(
                base_currency="EUR",
                quote_currency="INR",
                rate=Decimal("90"),
                rate_date=date(2026, 12, 24),
                rate_timestamp=as_of,
                rate_type="REFERENCE_EOD",
                provider_code="rbi_dbie",
            ),
            inverse=None,
            valuation_date=date(2026, 12, 24),
            as_of_ts=as_of,
        )

    # Wrong inverse FX pair
    with pytest.raises(InvalidFinancialValueError):
        resolve_fx_rate(
            from_currency="USD",
            to_currency="INR",
            direct=None,
            inverse=FxCandidate(
                base_currency="INR",
                quote_currency="EUR",
                rate=Decimal("0.011"),
                rate_date=date(2026, 12, 24),
                rate_timestamp=as_of,
                rate_type="REFERENCE_EOD",
                provider_code="rbi_dbie",
            ),
            valuation_date=date(2026, 12, 24),
            as_of_ts=as_of,
        )
