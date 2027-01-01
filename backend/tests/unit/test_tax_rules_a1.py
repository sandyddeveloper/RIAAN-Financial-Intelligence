"""Unit tests for Phase A1.1 effective-date-aware & calendar-month Indian tax rules."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from app.accounting.errors import InvalidFinancialValueError
from app.accounting.tax_rules import (
    TAX_DISCLAIMER,
    add_calendar_months,
    classify_indian_capital_gain,
    compute_sec_112a_unit_cost_base,
    is_more_than_calendar_months,
)

pytestmark = pytest.mark.unit


def test_calendar_month_boundaries_leap_years_and_month_ends() -> None:
    # Leap year Feb 29 -> +12 months clamps to Feb 28
    assert add_calendar_months(date(2024, 2, 29), 12) == date(2025, 2, 28)
    assert is_more_than_calendar_months(date(2024, 2, 29), date(2025, 2, 28), 12) is False
    assert is_more_than_calendar_months(date(2024, 2, 29), date(2025, 3, 1), 12) is True

    # Month-end Jan 31 -> +1 month clamps to Feb 28 (non-leap) or Feb 29 (leap)
    assert add_calendar_months(date(2023, 1, 31), 1) == date(2023, 2, 28)
    assert add_calendar_months(date(2024, 1, 31), 1) == date(2024, 2, 29)
    assert add_calendar_months(date(2023, 1, 31), 12) == date(2024, 1, 31)

    # Exactly 12 months vs >12 months for listed Indian equity
    r_exact_12 = classify_indian_capital_gain(
        asset_class="listed_in_equity",
        holding_period_start_date=date(2024, 1, 15),
        disposed_date=date(2025, 1, 15),
    )
    assert r_exact_12.term_classification == "STCG"
    assert r_exact_12.disclaimer == TAX_DISCLAIMER

    r_over_12 = classify_indian_capital_gain(
        asset_class="listed_in_equity",
        holding_period_start_date=date(2024, 1, 15),
        disposed_date=date(2025, 1, 16),
    )
    assert r_over_12.term_classification == "LTCG"

    # Exactly 24 months vs >24 months for global/unlisted equity
    assert (
        classify_indian_capital_gain(
            asset_class="global_equity",
            holding_period_start_date=date(2024, 1, 15),
            disposed_date=date(2026, 1, 15),
        ).term_classification
        == "STCG"
    )
    assert (
        classify_indian_capital_gain(
            asset_class="global_equity",
            holding_period_start_date=date(2024, 1, 15),
            disposed_date=date(2026, 1, 16),
        ).term_classification
        == "LTCG"
    )


def test_effective_date_aware_sec_50aa_gold_etf_and_vda_rules() -> None:
    # Sec 50AA specified debt MF acquired >= 2023-04-01 is ALWAYS STCG even after 36+ months
    r_50aa = classify_indian_capital_gain(
        asset_class="specified_debt_mf_50aa",
        holding_period_start_date=date(2023, 4, 1),
        disposed_date=date(2026, 12, 31),
    )
    assert r_50aa.term_classification == "STCG"

    # Pre-2023-04-01 debt MF: 36m before 2024-07-23, 24m on/after 2024-07-23
    assert (
        classify_indian_capital_gain(
            asset_class="debt_mf",
            holding_period_start_date=date(2022, 1, 1),
            disposed_date=date(2024, 7, 22),
        ).term_classification
        == "STCG"
    )
    assert (
        classify_indian_capital_gain(
            asset_class="debt_mf",
            holding_period_start_date=date(2022, 1, 1),
            disposed_date=date(2024, 7, 23),
        ).term_classification
        == "LTCG"
    )

    # Unconfirmed debt MF acquired >= 2023-04-01 -> UNKNOWN (conservative)
    assert (
        classify_indian_capital_gain(
            asset_class="debt_mf",
            holding_period_start_date=date(2023, 5, 1),
            disposed_date=date(2026, 5, 2),
        ).term_classification
        == "UNKNOWN"
    )

    # Gold ETF: 36m before 2024-07-23 vs 12m on/after 2024-07-23
    assert (
        classify_indian_capital_gain(
            asset_class="gold_etf",
            holding_period_start_date=date(2023, 1, 1),
            disposed_date=date(2024, 7, 22),
        ).term_classification
        == "STCG"
    )
    assert (
        classify_indian_capital_gain(
            asset_class="gold_etf",
            holding_period_start_date=date(2023, 1, 1),
            disposed_date=date(2024, 7, 23),
        ).term_classification
        == "LTCG"
    )

    # Crypto VDA
    assert (
        classify_indian_capital_gain(
            asset_class="crypto_vda",
            holding_period_start_date=date(2023, 1, 1),
            disposed_date=date(2026, 1, 1),
        ).term_classification
        == "VDA_FLAT"
    )
    assert (
        classify_indian_capital_gain(
            asset_class="crypto_vda",
            holding_period_start_date=date(2020, 1, 1),
            disposed_date=date(2021, 6, 1),
        ).term_classification
        == "UNKNOWN"
    )


def test_sec_112a_grandfathering_eligibility_and_errors() -> None:
    # Unconfirmed eligibility (default False) MUST NOT apply grandfathering
    cost_unconf, applied_unconf = compute_sec_112a_unit_cost_base(
        asset_class="listed_in_equity",
        acquired_date=date(2017, 6, 1),
        disposed_date=date(2025, 1, 10),
        actual_unit_cost_base=Decimal("100"),
        sale_unit_price_base=Decimal("250"),
        fmv_2018_01_31_unit_base=Decimal("180"),
    )
    assert applied_unconf is False
    assert cost_unconf == Decimal("100")

    # Eligible pre-2018-02-01 Indian equity disposed >= 2018-04-01 with sec_112a_eligible=True
    cost, applied = compute_sec_112a_unit_cost_base(
        asset_class="listed_in_equity",
        acquired_date=date(2017, 6, 1),
        disposed_date=date(2025, 1, 10),
        actual_unit_cost_base=Decimal("100"),
        sale_unit_price_base=Decimal("250"),
        fmv_2018_01_31_unit_base=Decimal("180"),
        sec_112a_eligible=True,
    )
    assert applied is True
    assert cost == Decimal("180")

    # Capped at sale price if sale < FMV
    cost2, applied2 = compute_sec_112a_unit_cost_base(
        asset_class="equity_mf",
        acquired_date=date(2017, 6, 1),
        disposed_date=date(2025, 1, 10),
        actual_unit_cost_base=Decimal("100"),
        sale_unit_price_base=Decimal("140"),
        fmv_2018_01_31_unit_base=Decimal("180"),
        sec_112a_eligible=True,
    )
    assert applied2 is True
    assert cost2 == Decimal("140")

    # Ineligible: global_equity does NOT get Sec 112A grandfathering even if flag is True
    cost3, applied3 = compute_sec_112a_unit_cost_base(
        asset_class="global_equity",
        acquired_date=date(2017, 6, 1),
        disposed_date=date(2025, 1, 10),
        actual_unit_cost_base=Decimal("100"),
        sale_unit_price_base=Decimal("250"),
        fmv_2018_01_31_unit_base=Decimal("180"),
        sec_112a_eligible=True,
    )
    assert applied3 is False
    assert cost3 == Decimal("100")

    # Disposal date outside in_2025_v1 validity window (e.g., 2027-04-01) -> UNKNOWN
    r_future = classify_indian_capital_gain(
        asset_class="listed_in_equity",
        holding_period_start_date=date(2024, 1, 1),
        disposed_date=date(2027, 4, 1),
        tax_rule_version="in_2025_v1",
    )
    assert r_future.term_classification == "UNKNOWN"

    with pytest.raises(InvalidFinancialValueError):
        classify_indian_capital_gain(
            asset_class="listed_in_equity",
            holding_period_start_date=date(2025, 1, 10),
            disposed_date=date(2025, 1, 1),
        )
