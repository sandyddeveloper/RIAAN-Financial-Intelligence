"""Effective-date-aware Indian tax-rule policy & calendar-month holding-period engine.

DISCLAIMER: All tax classifications and calculations produced by this module are
``ESTIMATED — NOT TAX-RETURN-READY`` and are provided for informational/analytical
purposes only. Always consult a qualified Chartered Accountant (CA) before tax filing.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from app.accounting.errors import InvalidFinancialValueError

TAX_DISCLAIMER = "ESTIMATED — NOT TAX-RETURN-READY (CONSULT A QUALIFIED CA)"
TAX_RULE_VALIDITY_WINDOWS: dict[str, tuple[date, date]] = {
    "in_2025_v1": (date(1900, 1, 1), date(2027, 3, 31)),
}
SUPPORTED_TAX_RULE_VERSIONS = frozenset(TAX_RULE_VALIDITY_WINDOWS.keys())

TaxAssetClass = Literal[
    "listed_in_equity",
    "equity_mf",
    "equity_etf",
    "debt_mf",
    "specified_debt_mf_50aa",
    "global_equity",
    "unlisted_equity",
    "gold_etf",
    "crypto_vda",
    "unknown",
]

TermClassification = Literal["STCG", "LTCG", "VDA_FLAT", "UNKNOWN"]

_SEC_50AA_EFFECTIVE_DATE = date(2023, 4, 1)
_FINANCE_ACT_2024_DATE = date(2024, 7, 23)
_VDA_EFFECTIVE_DATE = date(2022, 4, 1)
_SEC_112A_GRANDFATHER_ACQ_CUTOFF = date(2018, 2, 1)
_SEC_112A_GRANDFATHER_DISP_START = date(2018, 4, 1)
_SEC_112A_ELIGIBLE_CLASSES = frozenset({"listed_in_equity", "equity_mf", "equity_etf"})


def add_calendar_months(start_date: date, months: int) -> date:
    """Add ``months`` calendar months to ``start_date``, clamping to month-end."""
    if months < 0:
        raise InvalidFinancialValueError("months must be non-negative.")
    total_months = (start_date.year * 12 + (start_date.month - 1)) + months
    target_year = total_months // 12
    target_month = (total_months % 12) + 1
    last_day = calendar.monthrange(target_year, target_month)[1]
    return date(target_year, target_month, min(start_date.day, last_day))


def is_more_than_calendar_months(start_date: date, end_date: date, months: int) -> bool:
    """Return True iff ``end_date`` is strictly more than ``months`` calendar months after ``start_date``."""
    return end_date > add_calendar_months(start_date, months)


@dataclass(frozen=True)
class TaxClassificationResult:
    term_classification: TermClassification
    holding_days: int
    threshold_months: int | None
    rule_note: str
    disclaimer: str = TAX_DISCLAIMER


def classify_indian_capital_gain(
    *,
    asset_class: TaxAssetClass,
    holding_period_start_date: date,
    disposed_date: date,
    tax_rule_version: str = "in_2025_v1",
) -> TaxClassificationResult:
    """Classify an Indian capital-gain disposal using calendar-month & effective-date rules."""
    if tax_rule_version not in SUPPORTED_TAX_RULE_VERSIONS:
        raise InvalidFinancialValueError(
            f"Unsupported tax_rule_version {tax_rule_version!r}."
        )
    if disposed_date < holding_period_start_date:
        raise InvalidFinancialValueError(
            "disposed_date cannot precede holding_period_start_date."
        )

    holding_days = (disposed_date - holding_period_start_date).days

    valid_from, valid_to = TAX_RULE_VALIDITY_WINDOWS[tax_rule_version]
    if disposed_date < valid_from or disposed_date > valid_to:
        return TaxClassificationResult(
            term_classification="UNKNOWN",
            holding_days=holding_days,
            threshold_months=None,
            rule_note=(
                f"disposed_date {disposed_date.isoformat()} is outside {tax_rule_version} "
                f"validity window ({valid_from.isoformat()}..{valid_to.isoformat()}); "
                "manual CA review required."
            ),
        )

    if asset_class == "unknown":
        return TaxClassificationResult(
            term_classification="UNKNOWN",
            holding_days=holding_days,
            threshold_months=None,
            rule_note="Asset tax classification is unknown; manual CA review required.",
        )

    if asset_class == "crypto_vda":
        if disposed_date >= _VDA_EFFECTIVE_DATE:
            return TaxClassificationResult(
                term_classification="VDA_FLAT",
                holding_days=holding_days,
                threshold_months=None,
                rule_note="VDA Sec 115BBH regime (effective 2022-04-01); flat tax, no loss set-off.",
            )
        return TaxClassificationResult(
            term_classification="UNKNOWN",
            holding_days=holding_days,
            threshold_months=None,
            rule_note="Pre-2022-04-01 crypto disposal requires manual CA classification.",
        )

    if asset_class == "specified_debt_mf_50aa":
        if holding_period_start_date >= _SEC_50AA_EFFECTIVE_DATE:
            return TaxClassificationResult(
                term_classification="STCG",
                holding_days=holding_days,
                threshold_months=None,
                rule_note="Sec 50AA specified mutual fund acquired >= 2023-04-01: deemed STCG.",
            )
        # Pre-2023-04-01 debt MF follows legacy debt MF holding thresholds.
        threshold = 24 if disposed_date >= _FINANCE_ACT_2024_DATE else 36
        term: TermClassification = (
            "LTCG"
            if is_more_than_calendar_months(holding_period_start_date, disposed_date, threshold)
            else "STCG"
        )
        return TaxClassificationResult(
            term_classification=term,
            holding_days=holding_days,
            threshold_months=threshold,
            rule_note=f"Pre-2023-04-01 debt MF; {threshold}-month calendar threshold.",
        )

    if asset_class == "debt_mf":
        if holding_period_start_date >= _SEC_50AA_EFFECTIVE_DATE:
            # Without explicit equity-share confirmation, flag UNKNOWN rather than assuming 24m.
            return TaxClassificationResult(
                term_classification="UNKNOWN",
                holding_days=holding_days,
                threshold_months=None,
                rule_note=(
                    "Debt MF acquired >= 2023-04-01: confirm Sec 50AA applicability "
                    "(specified_debt_mf_50aa) vs >35% equity fund."
                ),
            )
        threshold = 24 if disposed_date >= _FINANCE_ACT_2024_DATE else 36
        term = (
            "LTCG"
            if is_more_than_calendar_months(holding_period_start_date, disposed_date, threshold)
            else "STCG"
        )
        return TaxClassificationResult(
            term_classification=term,
            holding_days=holding_days,
            threshold_months=threshold,
            rule_note=f"Pre-2023-04-01 debt MF; {threshold}-month calendar threshold.",
        )

    if asset_class in _SEC_112A_ELIGIBLE_CLASSES:
        threshold = 12
        term = (
            "LTCG"
            if is_more_than_calendar_months(holding_period_start_date, disposed_date, threshold)
            else "STCG"
        )
        return TaxClassificationResult(
            term_classification=term,
            holding_days=holding_days,
            threshold_months=threshold,
            rule_note="Listed Indian equity / equity MF / equity ETF: >12 calendar months for LTCG.",
        )

    if asset_class in {"global_equity", "unlisted_equity"}:
        threshold = 24
        term = (
            "LTCG"
            if is_more_than_calendar_months(holding_period_start_date, disposed_date, threshold)
            else "STCG"
        )
        return TaxClassificationResult(
            term_classification=term,
            holding_days=holding_days,
            threshold_months=threshold,
            rule_note="Global/unlisted equity: >24 calendar months for LTCG.",
        )

    if asset_class == "gold_etf":
        threshold = 12 if disposed_date >= _FINANCE_ACT_2024_DATE else 36
        term = (
            "LTCG"
            if is_more_than_calendar_months(holding_period_start_date, disposed_date, threshold)
            else "STCG"
        )
        return TaxClassificationResult(
            term_classification=term,
            holding_days=holding_days,
            threshold_months=threshold,
            rule_note=f"Gold ETF: >{threshold} calendar months for LTCG on {disposed_date.isoformat()}.",
        )

    return TaxClassificationResult(
        term_classification="UNKNOWN",
        holding_days=holding_days,
        threshold_months=None,
        rule_note="Unhandled asset class.",
    )


def compute_sec_112a_unit_cost_base(
    *,
    asset_class: TaxAssetClass,
    acquired_date: date,
    disposed_date: date,
    actual_unit_cost_base: Decimal,
    sale_unit_price_base: Decimal,
    fmv_2018_01_31_unit_base: Decimal | None,
    sec_112a_eligible: bool = False,
) -> tuple[Decimal, bool]:
    """Apply Sec 112A grandfathering only when statutory/STT eligibility is explicitly confirmed."""
    if (
        sec_112a_eligible
        and asset_class in _SEC_112A_ELIGIBLE_CLASSES
        and acquired_date < _SEC_112A_GRANDFATHER_ACQ_CUTOFF
        and disposed_date >= _SEC_112A_GRANDFATHER_DISP_START
        and fmv_2018_01_31_unit_base is not None
    ):
        capped_fmv = min(fmv_2018_01_31_unit_base, sale_unit_price_base)
        return max(actual_unit_cost_base, capped_fmv), True
    return actual_unit_cost_base, False
