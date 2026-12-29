"""Offline unit tests for Task 3.2 Phase 4 corporate-action calculations and OpenAPI routes."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from app.accounting.errors import InvalidFinancialValueError
from app.accounting.preview import canonical_preview_payload, compute_preview_sha256
from app.accounting.services.corporate_action_calc import calculate_corporate_action
from app.accounting.types import CorporateActionType
from app.main import create_app
from tests.conftest import make_test_settings

pytestmark = pytest.mark.unit


def test_split_and_reverse_split_preserve_cost_basis_and_handle_fractionals() -> None:
    split_res = calculate_corporate_action(
        action_type=CorporateActionType.SPLIT,
        eligible_quantity=Decimal("100"),
        eligible_cost_basis_base=Decimal("50000"),
        quantity_scale=0,
        allows_fractional=False,
        ratio_numerator=Decimal("5"),
        ratio_denominator=Decimal("1"),
    )
    assert split_res.calculated_new_qty == Decimal("500.000000000000")
    assert split_res.retained_parent_cost_base == Decimal("50000.000000")
    assert split_res.fractional_qty_residual == Decimal("0.000000000000")

    # 1:3 reverse split on 10 whole shares -> 3 shares + 0.333333333333 residual flagged for review.
    rev_res = calculate_corporate_action(
        action_type=CorporateActionType.REVERSE_SPLIT,
        eligible_quantity=Decimal("10"),
        eligible_cost_basis_base=Decimal("1000"),
        quantity_scale=0,
        allows_fractional=False,
        ratio_numerator=Decimal("1"),
        ratio_denominator=Decimal("3"),
        cash_in_lieu_policy="flag_manual_review",
    )
    assert rev_res.calculated_new_qty == Decimal("3.000000000000")
    assert rev_res.fractional_qty_residual > Decimal("0")
    assert rev_res.requires_manual_review is True

    with pytest.raises(InvalidFinancialValueError):
        calculate_corporate_action(
            action_type=CorporateActionType.SPLIT,
            eligible_quantity=Decimal("10"),
            eligible_cost_basis_base=Decimal("100"),
            quantity_scale=0,
            allows_fractional=False,
            ratio_numerator=Decimal("1"),
            ratio_denominator=Decimal("2"),
        )


def test_bonus_dividend_and_drip_calculations() -> None:
    bonus = calculate_corporate_action(
        action_type=CorporateActionType.BONUS,
        eligible_quantity=Decimal("101"),
        eligible_cost_basis_base=Decimal("10100"),
        quantity_scale=0,
        allows_fractional=False,
        ratio_numerator=Decimal("1"),
        ratio_denominator=Decimal("2"),
        cash_per_unit=Decimal("200"),
        cash_in_lieu_policy="book_cash",
    )
    assert bonus.calculated_new_qty == Decimal("151.000000000000")
    assert bonus.fractional_qty_residual == Decimal("0.500000000000")
    assert bonus.cash_in_lieu_expected == Decimal("100.000000")
    assert bonus.retained_parent_cost_base == Decimal("10100.000000")

    div = calculate_corporate_action(
        action_type=CorporateActionType.DIVIDEND,
        eligible_quantity=Decimal("100"),
        eligible_cost_basis_base=Decimal("5000"),
        quantity_scale=0,
        allows_fractional=False,
        cash_per_unit=Decimal("10"),
        tax_withheld=Decimal("100"),
    )
    assert div.gross_cash_amount == Decimal("1000.000000")
    assert div.net_cash_amount == Decimal("900.000000")

    drip = calculate_corporate_action(
        action_type=CorporateActionType.DIVIDEND_REINVEST,
        eligible_quantity=Decimal("100"),
        eligible_cost_basis_base=Decimal("5000"),
        quantity_scale=3,
        allows_fractional=True,
        cash_per_unit=Decimal("10"),
        tax_withheld=Decimal("100"),
        reinvestment_price=Decimal("45"),
    )
    assert drip.reinvested_units == Decimal("20.000000000000")
    assert drip.calculated_new_qty == Decimal("120.000000000000")


def test_merger_demerger_rights_and_identifier_changes() -> None:
    tgt = uuid4()
    merger = calculate_corporate_action(
        action_type=CorporateActionType.MERGER,
        eligible_quantity=Decimal("50"),
        eligible_cost_basis_base=Decimal("25000"),
        quantity_scale=0,
        allows_fractional=False,
        ratio_numerator=Decimal("2"),
        ratio_denominator=Decimal("1"),
        target_instrument_id=tgt,
    )
    assert merger.calculated_new_qty == Decimal("100.000000000000")
    assert merger.allocated_target_cost_base == Decimal("25000.000000")
    assert merger.retained_parent_cost_base == Decimal("0.000000")

    demerger = calculate_corporate_action(
        action_type=CorporateActionType.DEMERGER,
        eligible_quantity=Decimal("100"),
        eligible_cost_basis_base=Decimal("10000"),
        quantity_scale=0,
        allows_fractional=False,
        ratio_numerator=Decimal("1"),
        ratio_denominator=Decimal("1"),
        cost_allocation_ratio=Decimal("0.30"),
        target_instrument_id=tgt,
    )
    assert demerger.allocated_target_cost_base == Decimal("3000.000000")
    assert demerger.retained_parent_cost_base == Decimal("7000.000000")
    assert (
        demerger.allocated_target_cost_base + demerger.retained_parent_cost_base
        == Decimal("10000.000000")
    )

    rights = calculate_corporate_action(
        action_type=CorporateActionType.RIGHTS_ISSUE,
        eligible_quantity=Decimal("100"),
        eligible_cost_basis_base=Decimal("10000"),
        quantity_scale=0,
        allows_fractional=False,
        ratio_numerator=Decimal("1"),
        ratio_denominator=Decimal("4"),
        issue_price_per_unit=Decimal("80"),
        subscribed_quantity=Decimal("25"),
    )
    assert rights.net_cash_amount == Decimal("2000.000000")
    assert rights.calculated_new_qty == Decimal("125.000000000000")

    with pytest.raises(InvalidFinancialValueError):
        calculate_corporate_action(
            action_type=CorporateActionType.RIGHTS_ISSUE,
            eligible_quantity=Decimal("100"),
            eligible_cost_basis_base=Decimal("10000"),
            quantity_scale=0,
            allows_fractional=False,
            ratio_numerator=Decimal("1"),
            ratio_denominator=Decimal("4"),
            issue_price_per_unit=Decimal("80"),
            subscribed_quantity=Decimal("26"),
        )

    sym = calculate_corporate_action(
        action_type=CorporateActionType.SYMBOL_CHANGE,
        eligible_quantity=Decimal("100"),
        eligible_cost_basis_base=Decimal("10000"),
        quantity_scale=0,
        allows_fractional=False,
        ex_date=date(2026, 12, 29),
    )
    assert sym.calculated_new_qty == Decimal("100.000000000000")


def test_corporate_action_openapi_routes_registered() -> None:
    app = create_app(make_test_settings())
    paths = set(app.openapi()["paths"].keys())
    expected = {
        "/api/v1/corporate-actions",
        "/api/v1/corporate-actions/{corporate_action_id}",
        "/api/v1/corporate-actions/{corporate_action_id}/supersede",
        "/api/v1/portfolios/{portfolio_id}/corporate-actions/{corporate_action_id}/preview",
        "/api/v1/portfolios/{portfolio_id}/corporate-actions/applications",
        "/api/v1/portfolios/{portfolio_id}/corporate-actions/applications/{application_id}",
        "/api/v1/portfolios/{portfolio_id}/corporate-actions/applications/{application_id}/approve",
        "/api/v1/portfolios/{portfolio_id}/corporate-actions/applications/{application_id}/apply",
        "/api/v1/portfolios/{portfolio_id}/corporate-actions/applications/{application_id}/retry",
        "/api/v1/portfolios/{portfolio_id}/corporate-actions/applications/{application_id}/reverse",
    }
    assert expected.issubset(paths)


def test_preview_hash_changes_with_execution_inputs() -> None:
    base = canonical_preview_payload(
        corporate_action_id=UUID("11111111-1111-1111-1111-111111111111"),
        corporate_action_event_version=1,
        corporate_action_updated_at=None,
        event_status="VERIFIED",
        action_type="DIVIDEND",
        ex_date=date(2026, 6, 15),
        record_date=date(2026, 6, 15),
        allotment_date=None,
        ratio_numerator=None,
        ratio_denominator=None,
        cost_allocation_ratio=None,
        cash_per_unit=Decimal("10"),
        issue_price_per_unit=None,
        currency="INR",
        target_instrument_id=None,
        cash_in_lieu_policy="flag_manual_review",
        user_id=UUID("22222222-2222-2222-2222-222222222222"),
        portfolio_id=UUID("33333333-3333-3333-3333-333333333333"),
        account_id=UUID("44444444-4444-4444-4444-444444444444"),
        eligible_quantity=Decimal("100"),
        eligible_cost_basis_base=Decimal("10000"),
        affecting_txn_count=1,
        last_affecting_txn_id=None,
        last_affecting_sequence_no=1,
        quantity_scale=0,
        allows_fractional=False,
        cost_basis_method="WEIGHTED_AVERAGE",
        duplicate_check_status="NO_MATCH",
        matched_external_txn_id=None,
        calculated_new_qty=Decimal("100"),
        fractional_qty_residual=Decimal("0"),
        cash_in_lieu_expected=None,
    )
    p1 = dict(base)
    p1["execution_inputs"] = {
        "tax_withheld": "10.000000",
        "reinvestment_price": None,
        "subscribed_quantity": None,
        "new_identifier_type": None,
        "new_identifier_value": None,
        "fx_rate_to_base": "1.0000000000",
    }
    p2 = dict(base)
    p2["execution_inputs"] = {**p1["execution_inputs"], "tax_withheld": "25.000000"}
    p3 = dict(base)
    p3["execution_inputs"] = {**p1["execution_inputs"], "new_identifier_value": "NEW_SYM"}
    assert compute_preview_sha256(p1) != compute_preview_sha256(p2)
    assert compute_preview_sha256(p1) != compute_preview_sha256(p3)


def test_merger_cash_boot_cost_basis_allocation() -> None:
    # 1) Boot <= original cost basis, whole shares: cash_in_lieu_expected is 0 (never polluted by boot_cash).
    m1 = calculate_corporate_action(
        action_type=CorporateActionType.MERGER,
        eligible_quantity=Decimal("100"),
        eligible_cost_basis_base=Decimal("10000"),
        quantity_scale=0,
        allows_fractional=False,
        ratio_numerator=Decimal("2"),
        ratio_denominator=Decimal("1"),
        cash_per_unit=Decimal("25"),
        target_instrument_id=UUID("55555555-5555-5555-5555-555555555555"),
    )
    assert m1.gross_cash_amount == Decimal("2500.000000")
    assert m1.cash_in_lieu_expected == Decimal("0.000000")
    assert m1.allocated_target_cost_base == Decimal("7500.000000")

    # 1b) Merger with BOTH cash boot AND fractional target entitlement (using issue_price_per_unit for CIL).
    m1b = calculate_corporate_action(
        action_type=CorporateActionType.MERGER,
        eligible_quantity=Decimal("1"),
        eligible_cost_basis_base=Decimal("1000"),
        quantity_scale=0,
        allows_fractional=False,
        ratio_numerator=Decimal("1"),
        ratio_denominator=Decimal("2"),
        cash_per_unit=Decimal("50"),
        issue_price_per_unit=Decimal("200"),
        cash_in_lieu_policy="book_cash",
        target_instrument_id=UUID("55555555-5555-5555-5555-555555555555"),
    )
    assert m1b.gross_cash_amount == Decimal("50.000000")
    assert m1b.calculated_new_qty == Decimal("0.000000000000")
    assert m1b.fractional_qty_residual == Decimal("0.500000000000")
    assert m1b.cash_in_lieu_expected == Decimal("100.000000")
    assert m1b.requires_manual_review is False

    # 1c) Cross-currency merger cash boot: USD cash boot converted to INR base before cost allocation.
    m1c = calculate_corporate_action(
        action_type=CorporateActionType.MERGER,
        eligible_quantity=Decimal("1"),
        eligible_cost_basis_base=Decimal("10000"),
        eligible_cost_basis_native=Decimal("10000"),
        quantity_scale=0,
        allows_fractional=False,
        ratio_numerator=Decimal("1"),
        ratio_denominator=Decimal("1"),
        cash_per_unit=Decimal("50"),
        dividend_fx_to_base=Decimal("84"),
        reinvestment_fx_to_base=Decimal("84"),
        target_instrument_id=UUID("55555555-5555-5555-5555-555555555555"),
    )
    assert m1c.gross_cash_amount == Decimal("50.000000")
    # 50 USD * 84 = 4200 INR boot -> target_cost_base = 10000 - 4200 = 5800 INR; native = 5800 / 84 = 69.047619 USD.
    assert m1c.allocated_target_cost_base == Decimal("5800.000000")
    assert m1c.allocated_target_cost_native == Decimal("69.047619")

    # 2) Explicit cost_allocation_ratio splits original cost between target shares and cash boot.
    m2 = calculate_corporate_action(
        action_type=CorporateActionType.MERGER,
        eligible_quantity=Decimal("100"),
        eligible_cost_basis_base=Decimal("10000"),
        quantity_scale=0,
        allows_fractional=False,
        ratio_numerator=Decimal("2"),
        ratio_denominator=Decimal("1"),
        cost_allocation_ratio=Decimal("0.80"),
        cash_per_unit=Decimal("25"),
        target_instrument_id=UUID("55555555-5555-5555-5555-555555555555"),
    )
    assert m2.gross_cash_amount == Decimal("2500.000000")
    assert m2.allocated_target_cost_base == Decimal("8000.000000")

    # 3) Boot >= original cost basis & zero-cost original position: target_cost is exactly 0 (never artificial 0.000001).
    m3 = calculate_corporate_action(
        action_type=CorporateActionType.MERGER,
        eligible_quantity=Decimal("100"),
        eligible_cost_basis_base=Decimal("1000"),
        quantity_scale=0,
        allows_fractional=False,
        ratio_numerator=Decimal("2"),
        ratio_denominator=Decimal("1"),
        cash_per_unit=Decimal("25"),
        target_instrument_id=UUID("55555555-5555-5555-5555-555555555555"),
    )
    assert m3.gross_cash_amount == Decimal("2500.000000")
    assert m3.allocated_target_cost_base == Decimal("0.000000")

    m4 = calculate_corporate_action(
        action_type=CorporateActionType.MERGER,
        eligible_quantity=Decimal("100"),
        eligible_cost_basis_base=Decimal("0"),
        quantity_scale=0,
        allows_fractional=False,
        ratio_numerator=Decimal("1"),
        ratio_denominator=Decimal("1"),
        cash_per_unit=Decimal("10"),
        target_instrument_id=UUID("55555555-5555-5555-5555-555555555555"),
    )
    assert m4.gross_cash_amount == Decimal("1000.000000")
    assert m4.allocated_target_cost_base == Decimal("0.000000")


def test_cross_currency_dividend_reinvestment_calculation() -> None:
    # 10 shares, INR 1,000/share dividend -> INR 10,000 net.
    # USD/INR = 84.00 -> USD 119.047619 reinvestment amount. At $100 USD NAV -> 1 whole USD share.
    res = calculate_corporate_action(
        action_type=CorporateActionType.DIVIDEND_REINVEST,
        eligible_quantity=Decimal("10"),
        eligible_cost_basis_base=Decimal("84000"),
        quantity_scale=0,
        allows_fractional=False,
        cash_per_unit=Decimal("1000"),
        reinvestment_price=Decimal("100"),
        dividend_fx_to_base=Decimal("1"),
        reinvestment_fx_to_base=Decimal("84"),
        same_currency_reinvestment=False,
    )
    assert res.net_cash_amount == Decimal("10000.000000")
    assert res.reinvestment_amount_inst == Decimal("100.000000")
    assert res.reinvested_units == Decimal("1.000000000000")
    assert res.calculated_new_qty == Decimal("11.000000000000")

    # Distinct currencies with equal FX rates (e.g. EUR->INR 90 and GBP->INR 90) still run conversion path.
    eq_fx = calculate_corporate_action(
        action_type=CorporateActionType.DIVIDEND_REINVEST,
        eligible_quantity=Decimal("10"),
        eligible_cost_basis_base=Decimal("90000"),
        quantity_scale=0,
        allows_fractional=False,
        cash_per_unit=Decimal("100"),
        reinvestment_price=Decimal("100"),
        dividend_fx_to_base=Decimal("90"),
        reinvestment_fx_to_base=Decimal("90"),
        same_currency_reinvestment=False,
    )
    assert eq_fx.reinvested_units == Decimal("10.000000000000")
    assert eq_fx.reinvestment_amount_inst == Decimal("1000.000000")


def test_missing_cil_price_flags_manual_review_and_demerger_cil() -> None:
    # Bug #6: book_cash with missing cash_per_unit flags requires_manual_review=True instead of silently dropping.
    no_price = calculate_corporate_action(
        action_type=CorporateActionType.REVERSE_SPLIT,
        eligible_quantity=Decimal("5"),
        eligible_cost_basis_base=Decimal("5000"),
        quantity_scale=0,
        allows_fractional=False,
        ratio_numerator=Decimal("1"),
        ratio_denominator=Decimal("2"),
        cash_per_unit=None,
        cash_in_lieu_policy="book_cash",
    )
    assert no_price.fractional_qty_residual == Decimal("0.500000000000")
    assert no_price.cash_in_lieu_expected is None
    assert no_price.requires_manual_review is True

    # Bug #8: DEMERGER computes fractional cash_in_lieu_expected and native/base cost allocation.
    dem = calculate_corporate_action(
        action_type=CorporateActionType.DEMERGER,
        eligible_quantity=Decimal("5"),
        eligible_cost_basis_base=Decimal("84000"),
        eligible_cost_basis_native=Decimal("1000"),
        quantity_scale=0,
        allows_fractional=False,
        ratio_numerator=Decimal("1"),
        ratio_denominator=Decimal("2"),
        cost_allocation_ratio=Decimal("0.25"),
        cash_per_unit=Decimal("200"),
        target_instrument_id=UUID("66666666-6666-6666-6666-666666666666"),
        cash_in_lieu_policy="book_cash",
    )
    assert dem.calculated_new_qty == Decimal("2.000000000000")
    assert dem.fractional_qty_residual == Decimal("0.500000000000")
    assert dem.cash_in_lieu_expected == Decimal("100.000000")
    assert dem.allocated_target_cost_base == Decimal("21000.000000")
    assert dem.allocated_target_cost_native == Decimal("250.000000")
    assert dem.retained_parent_cost_native == Decimal("750.000000")
