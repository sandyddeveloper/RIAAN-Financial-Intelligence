"""Pure deterministic Decimal calculation strategies for corporate actions.

Matches docs/architecture/accounting/CORPORATE_ACTIONS_DESIGN.md §2-§3:
- Zero binary float arithmetic.
- Explicit per-action-type calculation, validation, and fractional handling.
- Strict economic cost-basis conservation.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_DOWN, Decimal
from uuid import UUID

from app.accounting.decimal_ctx import (
    CALC_CONTEXT,
    quantize_fiat,
    quantize_price,
    quantize_qty,
    round_half_even_6,
)
from app.accounting.errors import InvalidFinancialValueError
from app.accounting.types import CorporateActionType

_ZERO_FIAT = Decimal("0.000000")
_ZERO_QTY = Decimal("0.000000000000")


@dataclass(frozen=True)
class CorporateActionCalcResult:
    """Deterministic output of a corporate-action calculation for a single account."""

    action_type: CorporateActionType
    eligible_quantity: Decimal
    eligible_cost_basis_base: Decimal
    calculated_new_qty: Decimal | None
    fractional_qty_residual: Decimal | None
    cash_in_lieu_expected: Decimal | None
    gross_cash_amount: Decimal
    tax_withheld: Decimal
    net_cash_amount: Decimal
    allocated_target_cost_base: Decimal
    retained_parent_cost_base: Decimal
    reinvested_units: Decimal | None
    requires_manual_review: bool
    reinvestment_amount_inst: Decimal | None = None
    eligible_cost_basis_native: Decimal = _ZERO_FIAT
    allocated_target_cost_native: Decimal = _ZERO_FIAT
    retained_parent_cost_native: Decimal = _ZERO_FIAT


def _floor_to_scale(value: Decimal, scale: int) -> Decimal:
    quant = Decimal(10) ** (-scale)
    return value.quantize(quant, rounding=ROUND_DOWN, context=CALC_CONTEXT)


def _require_positive_ratio(num: Decimal | None, den: Decimal | None, *, label: str) -> tuple[Decimal, Decimal]:
    if num is None or den is None or num <= Decimal("0") or den <= Decimal("0"):
        raise InvalidFinancialValueError(
            f"{label} requires positive ratio_numerator and ratio_denominator."
        )
    return num, den


def calculate_corporate_action(
    *,
    action_type: CorporateActionType,
    eligible_quantity: Decimal,
    eligible_cost_basis_base: Decimal,
    quantity_scale: int,
    allows_fractional: bool,
    ratio_numerator: Decimal | None = None,
    ratio_denominator: Decimal | None = None,
    cost_allocation_ratio: Decimal | None = None,
    cash_per_unit: Decimal | None = None,
    issue_price_per_unit: Decimal | None = None,
    target_instrument_id: UUID | None = None,
    cash_in_lieu_policy: str = "book_cash",
    tax_withheld: Decimal = _ZERO_FIAT,
    reinvestment_price: Decimal | None = None,
    subscribed_quantity: Decimal | None = None,
    ex_date: date | None = None,
    dividend_fx_to_base: Decimal = Decimal("1"),
    reinvestment_fx_to_base: Decimal = Decimal("1"),
    same_currency_reinvestment: bool = True,
    eligible_cost_basis_native: Decimal | None = None,
) -> CorporateActionCalcResult:
    """Compute exact deterministic quantities, cost basis, and cash effects for an event."""
    if eligible_quantity < _ZERO_QTY or eligible_cost_basis_base < _ZERO_FIAT:
        raise InvalidFinancialValueError("Eligible quantity and cost basis must be non-negative.")
    if cash_in_lieu_policy not in ("book_cash", "flag_manual_review"):
        raise InvalidFinancialValueError(
            f"Unsupported cash_in_lieu_policy {cash_in_lieu_policy!r}."
        )

    eff_scale = 0 if not allows_fractional else quantity_scale
    orig_cost_base = quantize_fiat(eligible_cost_basis_base)
    orig_cost_native = (
        quantize_fiat(eligible_cost_basis_native)
        if eligible_cost_basis_native is not None
        else orig_cost_base
    )

    if action_type in (CorporateActionType.SPLIT, CorporateActionType.REVERSE_SPLIT):
        num, den = _require_positive_ratio(ratio_numerator, ratio_denominator, label=action_type.value)
        if action_type == CorporateActionType.SPLIT and num <= den:
            raise InvalidFinancialValueError("SPLIT requires ratio_numerator > ratio_denominator.")
        if action_type == CorporateActionType.REVERSE_SPLIT and num >= den:
            raise InvalidFinancialValueError("REVERSE_SPLIT requires ratio_numerator < ratio_denominator.")

        raw_new = CALC_CONTEXT.divide(CALC_CONTEXT.multiply(eligible_quantity, num), den)
        floored = quantize_qty(_floor_to_scale(raw_new, eff_scale))
        residual = quantize_qty(raw_new - floored)
        if residual < _ZERO_QTY:
            residual = _ZERO_QTY
        has_cil_price = cash_per_unit is not None and cash_per_unit > Decimal("0")
        manual_review = residual > _ZERO_QTY and (
            cash_in_lieu_policy == "flag_manual_review"
            or (cash_in_lieu_policy == "book_cash" and not has_cil_price)
        )
        cil_expected = (
            round_half_even_6(CALC_CONTEXT.multiply(residual, cash_per_unit))
            if (residual > _ZERO_QTY and has_cil_price and cash_in_lieu_policy == "book_cash")
            else (_ZERO_FIAT if residual == _ZERO_QTY else None)
        )
        return CorporateActionCalcResult(
            action_type=action_type,
            eligible_quantity=quantize_qty(eligible_quantity),
            eligible_cost_basis_base=orig_cost_base,
            calculated_new_qty=floored,
            fractional_qty_residual=residual,
            cash_in_lieu_expected=cil_expected,
            gross_cash_amount=_ZERO_FIAT,
            tax_withheld=_ZERO_FIAT,
            net_cash_amount=_ZERO_FIAT,
            allocated_target_cost_base=_ZERO_FIAT,
            retained_parent_cost_base=orig_cost_base,
            reinvested_units=None,
            requires_manual_review=manual_review,
            eligible_cost_basis_native=orig_cost_native,
            allocated_target_cost_native=_ZERO_FIAT,
            retained_parent_cost_native=orig_cost_native,
        )

    if action_type == CorporateActionType.BONUS:
        num, den = _require_positive_ratio(ratio_numerator, ratio_denominator, label="BONUS")
        raw_bonus = CALC_CONTEXT.divide(CALC_CONTEXT.multiply(eligible_quantity, num), den)
        floored_bonus = quantize_qty(_floor_to_scale(raw_bonus, eff_scale))
        residual = quantize_qty(raw_bonus - floored_bonus)
        if residual < _ZERO_QTY:
            residual = _ZERO_QTY
        has_cil_price = cash_per_unit is not None and cash_per_unit > Decimal("0")
        manual_review = residual > _ZERO_QTY and (
            cash_in_lieu_policy == "flag_manual_review"
            or (cash_in_lieu_policy == "book_cash" and not has_cil_price)
        )
        cil_expected = (
            round_half_even_6(CALC_CONTEXT.multiply(residual, cash_per_unit))
            if (residual > _ZERO_QTY and has_cil_price and cash_in_lieu_policy == "book_cash")
            else (_ZERO_FIAT if residual == _ZERO_QTY else None)
        )
        return CorporateActionCalcResult(
            action_type=action_type,
            eligible_quantity=quantize_qty(eligible_quantity),
            eligible_cost_basis_base=orig_cost_base,
            calculated_new_qty=quantize_qty(eligible_quantity + floored_bonus),
            fractional_qty_residual=residual,
            cash_in_lieu_expected=cil_expected,
            gross_cash_amount=_ZERO_FIAT,
            tax_withheld=_ZERO_FIAT,
            net_cash_amount=_ZERO_FIAT,
            allocated_target_cost_base=_ZERO_FIAT,
            retained_parent_cost_base=orig_cost_base,
            reinvested_units=None,
            requires_manual_review=manual_review,
            eligible_cost_basis_native=orig_cost_native,
            allocated_target_cost_native=_ZERO_FIAT,
            retained_parent_cost_native=orig_cost_native,
        )

    if action_type == CorporateActionType.DIVIDEND:
        if cash_per_unit is None or cash_per_unit <= Decimal("0"):
            raise InvalidFinancialValueError("DIVIDEND requires cash_per_unit > 0.")
        tax_dec = quantize_fiat(tax_withheld)
        if tax_dec < _ZERO_FIAT:
            raise InvalidFinancialValueError("tax_withheld must be non-negative.")
        gross = round_half_even_6(CALC_CONTEXT.multiply(eligible_quantity, cash_per_unit))
        if tax_dec > gross:
            raise InvalidFinancialValueError("tax_withheld cannot exceed gross dividend amount.")
        net = quantize_fiat(gross - tax_dec)
        return CorporateActionCalcResult(
            action_type=action_type,
            eligible_quantity=quantize_qty(eligible_quantity),
            eligible_cost_basis_base=quantize_fiat(eligible_cost_basis_base),
            calculated_new_qty=quantize_qty(eligible_quantity),
            fractional_qty_residual=_ZERO_QTY,
            cash_in_lieu_expected=None,
            gross_cash_amount=gross,
            tax_withheld=tax_dec,
            net_cash_amount=net,
            allocated_target_cost_base=_ZERO_FIAT,
            retained_parent_cost_base=quantize_fiat(eligible_cost_basis_base),
            reinvested_units=None,
            requires_manual_review=False,
        )

    if action_type == CorporateActionType.DIVIDEND_REINVEST:
        if cash_per_unit is None or cash_per_unit <= Decimal("0"):
            raise InvalidFinancialValueError("DIVIDEND_REINVEST requires cash_per_unit > 0.")
        if reinvestment_price is None or reinvestment_price <= Decimal("0"):
            raise InvalidFinancialValueError(
                "DIVIDEND_REINVEST requires positive reinvestment_price / NAV."
            )
        tax_dec = quantize_fiat(tax_withheld)
        if tax_dec < _ZERO_FIAT:
            raise InvalidFinancialValueError("tax_withheld must be non-negative.")
        gross = round_half_even_6(CALC_CONTEXT.multiply(eligible_quantity, cash_per_unit))
        if tax_dec > gross:
            raise InvalidFinancialValueError("tax_withheld cannot exceed gross dividend amount.")
        net = quantize_fiat(gross - tax_dec)
        net_base = round_half_even_6(CALC_CONTEXT.multiply(net, dividend_fx_to_base))
        if same_currency_reinvestment:
            reinv_amt_inst = net
        else:
            if reinvestment_fx_to_base <= Decimal("0"):
                raise InvalidFinancialValueError("reinvestment_fx_to_base must be strictly positive.")
            reinv_amt_inst = round_half_even_6(
                CALC_CONTEXT.divide(net_base, reinvestment_fx_to_base)
            )
        price_dec = quantize_price(reinvestment_price)
        raw_units = CALC_CONTEXT.divide(reinv_amt_inst, price_dec)
        reinvested = quantize_qty(_floor_to_scale(raw_units, eff_scale))
        residual = quantize_qty(raw_units - reinvested)
        actual_invested_inst = round_half_even_6(CALC_CONTEXT.multiply(reinvested, price_dec))
        actual_invested_base = round_half_even_6(
            CALC_CONTEXT.multiply(actual_invested_inst, reinvestment_fx_to_base)
        )
        return CorporateActionCalcResult(
            action_type=action_type,
            eligible_quantity=quantize_qty(eligible_quantity),
            eligible_cost_basis_base=quantize_fiat(eligible_cost_basis_base),
            calculated_new_qty=quantize_qty(eligible_quantity + reinvested),
            fractional_qty_residual=residual,
            cash_in_lieu_expected=None,
            gross_cash_amount=gross,
            tax_withheld=tax_dec,
            net_cash_amount=net,
            allocated_target_cost_base=_ZERO_FIAT,
            retained_parent_cost_base=quantize_fiat(eligible_cost_basis_base + actual_invested_base),
            reinvested_units=reinvested,
            requires_manual_review=False,
            reinvestment_amount_inst=actual_invested_inst,
        )

    if action_type == CorporateActionType.MERGER:
        if target_instrument_id is None:
            raise InvalidFinancialValueError("MERGER requires target_instrument_id.")
        num, den = _require_positive_ratio(ratio_numerator, ratio_denominator, label="MERGER")
        raw_new = CALC_CONTEXT.divide(CALC_CONTEXT.multiply(eligible_quantity, num), den)
        floored = quantize_qty(_floor_to_scale(raw_new, eff_scale))
        residual = quantize_qty(raw_new - floored)
        boot_cash = (
            round_half_even_6(CALC_CONTEXT.multiply(eligible_quantity, cash_per_unit))
            if (cash_per_unit is not None and cash_per_unit > Decimal("0"))
            else _ZERO_FIAT
        )
        # Keep cash boot (cash_per_unit) strictly separate from fractional-share CIL (issue_price_per_unit).
        has_cil_price = issue_price_per_unit is not None and issue_price_per_unit > Decimal("0")
        manual_review = residual > _ZERO_QTY and (
            cash_in_lieu_policy == "flag_manual_review"
            or (cash_in_lieu_policy == "book_cash" and not has_cil_price)
        )
        cil_expected = (
            round_half_even_6(CALC_CONTEXT.multiply(residual, issue_price_per_unit))
            if (residual > _ZERO_QTY and has_cil_price and cash_in_lieu_policy == "book_cash")
            else (_ZERO_FIAT if residual == _ZERO_QTY else None)
        )
        if boot_cash > _ZERO_FIAT:
            if dividend_fx_to_base <= Decimal("0"):
                raise InvalidFinancialValueError("dividend_fx_to_base must be strictly positive.")
            boot_cash_base = round_half_even_6(CALC_CONTEXT.multiply(boot_cash, dividend_fx_to_base))
            if cost_allocation_ratio is not None:
                if cost_allocation_ratio <= Decimal("0") or cost_allocation_ratio >= Decimal("1"):
                    raise InvalidFinancialValueError(
                        "MERGER cost_allocation_ratio must be strictly in (0, 1) when provided."
                    )
                target_cost = round_half_even_6(
                    CALC_CONTEXT.multiply(orig_cost_base, cost_allocation_ratio)
                )
            else:
                boot_cost = min(orig_cost_base, boot_cash_base)
                target_cost = quantize_fiat(orig_cost_base - boot_cost)
        else:
            target_cost = orig_cost_base
        if reinvestment_fx_to_base <= Decimal("0"):
            raise InvalidFinancialValueError("reinvestment_fx_to_base must be strictly positive.")
        target_cost_native = (
            target_cost
            if reinvestment_fx_to_base == Decimal("1")
            else round_half_even_6(CALC_CONTEXT.divide(target_cost, reinvestment_fx_to_base))
        )
        return CorporateActionCalcResult(
            action_type=action_type,
            eligible_quantity=quantize_qty(eligible_quantity),
            eligible_cost_basis_base=orig_cost_base,
            calculated_new_qty=floored,
            fractional_qty_residual=residual,
            cash_in_lieu_expected=cil_expected,
            gross_cash_amount=boot_cash,
            tax_withheld=_ZERO_FIAT,
            net_cash_amount=boot_cash,
            allocated_target_cost_base=target_cost,
            retained_parent_cost_base=_ZERO_FIAT,
            reinvested_units=None,
            requires_manual_review=manual_review,
            eligible_cost_basis_native=orig_cost_native,
            allocated_target_cost_native=target_cost_native,
            retained_parent_cost_native=_ZERO_FIAT,
        )

    if action_type == CorporateActionType.DEMERGER:
        if target_instrument_id is None:
            raise InvalidFinancialValueError("DEMERGER requires target_instrument_id.")
        num, den = _require_positive_ratio(ratio_numerator, ratio_denominator, label="DEMERGER")
        if (
            cost_allocation_ratio is None
            or cost_allocation_ratio <= Decimal("0")
            or cost_allocation_ratio >= Decimal("1")
        ):
            raise InvalidFinancialValueError(
                "DEMERGER requires cost_allocation_ratio strictly in (0, 1)."
            )
        raw_new = CALC_CONTEXT.divide(CALC_CONTEXT.multiply(eligible_quantity, num), den)
        floored = quantize_qty(_floor_to_scale(raw_new, eff_scale))
        residual = quantize_qty(raw_new - floored)
        has_cil_price = cash_per_unit is not None and cash_per_unit > Decimal("0")
        manual_review = residual > _ZERO_QTY and (
            cash_in_lieu_policy == "flag_manual_review"
            or (cash_in_lieu_policy == "book_cash" and not has_cil_price)
        )
        cil_expected = (
            round_half_even_6(CALC_CONTEXT.multiply(residual, cash_per_unit))
            if (residual > _ZERO_QTY and has_cil_price and cash_in_lieu_policy == "book_cash")
            else (_ZERO_FIAT if residual == _ZERO_QTY else None)
        )
        target_cost_base = round_half_even_6(
            CALC_CONTEXT.multiply(orig_cost_base, cost_allocation_ratio)
        )
        parent_cost_base = quantize_fiat(orig_cost_base - target_cost_base)
        target_cost_native = round_half_even_6(
            CALC_CONTEXT.multiply(orig_cost_native, cost_allocation_ratio)
        )
        parent_cost_native = quantize_fiat(orig_cost_native - target_cost_native)
        return CorporateActionCalcResult(
            action_type=action_type,
            eligible_quantity=quantize_qty(eligible_quantity),
            eligible_cost_basis_base=orig_cost_base,
            calculated_new_qty=floored,
            fractional_qty_residual=residual,
            cash_in_lieu_expected=cil_expected,
            gross_cash_amount=_ZERO_FIAT,
            tax_withheld=_ZERO_FIAT,
            net_cash_amount=_ZERO_FIAT,
            allocated_target_cost_base=target_cost_base,
            retained_parent_cost_base=parent_cost_base,
            reinvested_units=None,
            requires_manual_review=manual_review,
            eligible_cost_basis_native=orig_cost_native,
            allocated_target_cost_native=target_cost_native,
            retained_parent_cost_native=parent_cost_native,
        )

    if action_type == CorporateActionType.RIGHTS_ISSUE:
        num, den = _require_positive_ratio(ratio_numerator, ratio_denominator, label="RIGHTS_ISSUE")
        if issue_price_per_unit is None or issue_price_per_unit <= Decimal("0"):
            raise InvalidFinancialValueError("RIGHTS_ISSUE requires issue_price_per_unit > 0.")
        max_entitlement = quantize_qty(
            _floor_to_scale(CALC_CONTEXT.divide(CALC_CONTEXT.multiply(eligible_quantity, num), den), eff_scale)
        )
        sub_qty = quantize_qty(subscribed_quantity) if subscribed_quantity is not None else _ZERO_QTY
        if sub_qty < _ZERO_QTY or sub_qty > max_entitlement:
            raise InvalidFinancialValueError(
                f"RIGHTS_ISSUE subscribed_quantity ({sub_qty}) must be in [0, {max_entitlement}]."
            )
        sub_cost = round_half_even_6(CALC_CONTEXT.multiply(sub_qty, issue_price_per_unit))
        return CorporateActionCalcResult(
            action_type=action_type,
            eligible_quantity=quantize_qty(eligible_quantity),
            eligible_cost_basis_base=quantize_fiat(eligible_cost_basis_base),
            calculated_new_qty=quantize_qty(eligible_quantity + sub_qty),
            fractional_qty_residual=_ZERO_QTY,
            cash_in_lieu_expected=None,
            gross_cash_amount=sub_cost,
            tax_withheld=_ZERO_FIAT,
            net_cash_amount=sub_cost,
            allocated_target_cost_base=sub_cost,
            retained_parent_cost_base=quantize_fiat(eligible_cost_basis_base + sub_cost),
            reinvested_units=sub_qty,
            requires_manual_review=False,
        )

    if action_type in (CorporateActionType.SYMBOL_CHANGE, CorporateActionType.ISIN_CHANGE):
        if ex_date is None:
            raise InvalidFinancialValueError(f"{action_type.value} requires ex_date.")
        return CorporateActionCalcResult(
            action_type=action_type,
            eligible_quantity=quantize_qty(eligible_quantity),
            eligible_cost_basis_base=quantize_fiat(eligible_cost_basis_base),
            calculated_new_qty=quantize_qty(eligible_quantity),
            fractional_qty_residual=_ZERO_QTY,
            cash_in_lieu_expected=None,
            gross_cash_amount=_ZERO_FIAT,
            tax_withheld=_ZERO_FIAT,
            net_cash_amount=_ZERO_FIAT,
            allocated_target_cost_base=_ZERO_FIAT,
            retained_parent_cost_base=quantize_fiat(eligible_cost_basis_base),
            reinvested_units=None,
            requires_manual_review=False,
        )

    raise InvalidFinancialValueError(f"Unsupported corporate action type: {action_type!r}.")
