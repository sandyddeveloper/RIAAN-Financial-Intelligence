"""Pure deterministic Decimal return-metrics engine (Stage 5).

Zero database I/O and zero binary float arithmetic.
Implements:
- XIRR (annualized money-weighted return via bracketed Newton-Raphson + bisection)
- CAGR (single-initial-investment compound annual growth rate)
- TWR (time-weighted return with end-of-day external cash-flow netting and boundary validation)
- MWR (cumulative Modified Dietz money-weighted return)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from app.accounting.decimal_ctx import CALC_CONTEXT, quantize_return

_ZERO = Decimal("0")
_ONE = Decimal("1")
_DAYS_PER_YEAR = Decimal("365")
_ZERO_RET = Decimal("0.00000000")

_XIRR_MIN = Decimal("-0.9999")
_XIRR_MAX = Decimal("100.0")
_XIRR_TOL = Decimal("1e-10")
_XIRR_BRACKET_GRID: tuple[Decimal, ...] = (
    Decimal("-0.9999"),
    Decimal("-0.99"),
    Decimal("-0.9"),
    Decimal("-0.75"),
    Decimal("-0.5"),
    Decimal("-0.25"),
    Decimal("-0.1"),
    Decimal("0"),
    Decimal("0.05"),
    Decimal("0.1"),
    Decimal("0.2"),
    Decimal("0.5"),
    Decimal("1"),
    Decimal("2"),
    Decimal("5"),
    Decimal("10"),
    Decimal("25"),
    Decimal("50"),
    Decimal("100"),
)
_MAX_RETURN_ABS = Decimal("999999")  # Fits NUMERIC(14, 8) safely.


@dataclass(frozen=True)
class ValuationPoint:
    """Historical or current portfolio valuation boundary point."""

    valuation_date: date
    total_market_value: Decimal | None
    completeness_status: str


@dataclass(frozen=True)
class ReturnMetricsResult:
    """Deterministic portfolio return metrics quantized to 8 decimal places."""

    xirr: Decimal | None
    cagr: Decimal | None
    twr_cumulative: Decimal | None
    mwr_cumulative: Decimal | None
    warnings: tuple[dict[str, Any], ...]


def _npv_and_deriv(
    flows: list[tuple[Decimal, Decimal]],
    rate: Decimal,
) -> tuple[Decimal, Decimal] | None:
    """Evaluate exact Decimal NPV(rate) and dNPV/dr under 34-digit CALC_CONTEXT."""
    base = CALC_CONTEXT.add(_ONE, rate)
    if base <= _ZERO:
        return None
    npv = _ZERO
    deriv = _ZERO
    try:
        for t_years, cf in flows:
            denom = CALC_CONTEXT.power(base, t_years)
            if denom == _ZERO:
                return None
            term = CALC_CONTEXT.divide(cf, denom)
            npv = CALC_CONTEXT.add(npv, term)
            if t_years != _ZERO:
                d_denom = CALC_CONTEXT.multiply(denom, base)
                d_term = CALC_CONTEXT.divide(
                    CALC_CONTEXT.multiply(-t_years, cf),
                    d_denom,
                )
                deriv = CALC_CONTEXT.add(deriv, d_term)
    except (InvalidOperation, ZeroDivisionError):
        return None
    if not (npv.is_finite() and deriv.is_finite()):
        return None
    return npv, deriv


def _npv_only(flows: list[tuple[Decimal, Decimal]], rate: Decimal) -> Decimal | None:
    res = _npv_and_deriv(flows, rate)
    return res[0] if res is not None else None


def compute_xirr(
    *,
    daily_portfolio_flows: dict[date, Decimal],
    valuation_date: date,
    total_market_value: Decimal | None,
    completeness_status: str,
) -> tuple[Decimal | None, dict[str, Any] | None]:
    """Compute annualized XIRR using investor-perspective cash flows.

    Investor-perspective signs:
    - Portfolio inflow (deposit / external transfer-in) -> negative cash flow
    - Portfolio outflow (withdrawal / external transfer-out) -> positive cash flow
    - Terminal ``total_market_value`` on ``valuation_date`` -> positive cash flow
    """
    if completeness_status == "INCOMPLETE" or total_market_value is None:
        return None, None

    non_zero = {
        d: amt for d, amt in daily_portfolio_flows.items() if d <= valuation_date and amt != _ZERO
    }
    if not non_zero:
        return None, None

    d0 = min(non_zero.keys())
    holding_days = (valuation_date - d0).days
    if holding_days < 1:
        return None, {"code": "XIRR_HOLDING_PERIOD_LT_1_DAY", "days": holding_days}

    combined_by_date: dict[date, Decimal] = {d: -amt for d, amt in non_zero.items()}
    combined_by_date[valuation_date] = (
        combined_by_date.get(valuation_date, _ZERO) + total_market_value
    )
    investor_flows = [
        (d, amt) for d, amt in sorted(combined_by_date.items()) if amt != _ZERO
    ]
    if len(investor_flows) < 2:
        return None, {"code": "XIRR_INSUFFICIENT_FLOWS"}

    has_pos = any(amt > _ZERO for _, amt in investor_flows)
    has_neg = any(amt < _ZERO for _, amt in investor_flows)
    if not (has_pos and has_neg):
        return None, {"code": "XIRR_NO_SIGN_CHANGE"}

    scaled_flows: list[tuple[Decimal, Decimal]] = [
        (CALC_CONTEXT.divide(Decimal((d - d0).days), _DAYS_PER_YEAR), amt)
        for d, amt in investor_flows
    ]
    max_cf = max(abs(amt) for _, amt in scaled_flows)
    tol = max(_XIRR_TOL, CALC_CONTEXT.multiply(max_cf, Decimal("1e-12")))

    # 1. Bracketed Newton-Raphson from r = 0.1.
    r = Decimal("0.1")
    for _ in range(60):
        eval_res = _npv_and_deriv(scaled_flows, r)
        if eval_res is None:
            break
        npv, deriv = eval_res
        if abs(npv) <= tol:
            if abs(r) <= _MAX_RETURN_ABS:
                return quantize_return(r, field_name="xirr"), None
            return None, {"code": "XIRR_OUT_OF_RANGE"}
        if deriv == _ZERO:
            break
        step = CALC_CONTEXT.divide(npv, deriv)
        nxt = CALC_CONTEXT.subtract(r, step)
        if nxt < _XIRR_MIN or nxt > _XIRR_MAX:
            break
        if abs(nxt - r) < Decimal("1e-14"):
            chk = _npv_only(scaled_flows, nxt)
            if chk is not None and abs(chk) <= tol and abs(nxt) <= _MAX_RETURN_ABS:
                return quantize_return(nxt, field_name="xirr"), None
        r = nxt

    # 2. Deterministic grid bracket + bisection fallback on [-0.9999, 100.0].
    bracket: tuple[Decimal, Decimal, Decimal, Decimal] | None = None
    prev_x = _XIRR_BRACKET_GRID[0]
    prev_f = _npv_only(scaled_flows, prev_x)
    if prev_f is not None and abs(prev_f) <= tol:
        return quantize_return(prev_x, field_name="xirr"), None

    for cur_x in _XIRR_BRACKET_GRID[1:]:
        cur_f = _npv_only(scaled_flows, cur_x)
        if cur_f is not None and abs(cur_f) <= tol:
            return quantize_return(cur_x, field_name="xirr"), None
        if prev_f is not None and cur_f is not None and (prev_f * cur_f) < _ZERO:
            bracket = (prev_x, cur_x, prev_f, cur_f)
            break
        prev_x, prev_f = cur_x, cur_f

    if bracket is None:
        return None, {"code": "XIRR_NON_CONVERGENT"}

    lo, hi, f_lo, _f_hi = bracket
    for _ in range(120):
        mid = CALC_CONTEXT.divide(CALC_CONTEXT.add(lo, hi), Decimal("2"))
        f_mid = _npv_only(scaled_flows, mid)
        if f_mid is None:
            return None, {"code": "XIRR_NON_CONVERGENT"}
        if abs(f_mid) <= tol or abs(hi - lo) <= Decimal("1e-12"):
            if abs(f_mid) <= max(tol, Decimal("1e-6")) and abs(mid) <= _MAX_RETURN_ABS:
                return quantize_return(mid, field_name="xirr"), None
            return None, {"code": "XIRR_NON_CONVERGENT"}
        if (f_lo * f_mid) <= _ZERO:
            hi, _f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid

    return None, {"code": "XIRR_NON_CONVERGENT"}


def compute_cagr(
    *,
    daily_portfolio_flows: dict[date, Decimal],
    valuation_date: date,
    total_market_value: Decimal | None,
    completeness_status: str,
) -> tuple[Decimal | None, dict[str, Any] | None]:
    """Compute CAGR strictly under the approved single-initial-investment rule."""
    if completeness_status == "INCOMPLETE" or total_market_value is None:
        return None, None

    non_zero = {
        d: amt for d, amt in daily_portfolio_flows.items() if d <= valuation_date and amt != _ZERO
    }
    if not non_zero:
        return None, None
    if len(non_zero) != 1:
        return None, {"code": "CAGR_REQUIRES_SINGLE_INITIAL_INVESTMENT"}

    start_date, v_start = next(iter(non_zero.items()))
    days = (valuation_date - start_date).days
    if v_start <= _ZERO or total_market_value <= _ZERO or days < 1:
        return None, {"code": "CAGR_INVALID_BOUNDARY", "days": days}

    ratio = CALC_CONTEXT.divide(total_market_value, v_start)
    exponent = CALC_CONTEXT.divide(_DAYS_PER_YEAR, Decimal(days))
    cagr = CALC_CONTEXT.subtract(CALC_CONTEXT.power(ratio, exponent), _ONE)
    if not cagr.is_finite() or abs(cagr) > _MAX_RETURN_ABS:
        return None, {"code": "CAGR_OUT_OF_RANGE"}
    return quantize_return(cagr, field_name="cagr"), None


def compute_twr(
    *,
    daily_portfolio_flows: dict[date, Decimal],
    historical_valuations: dict[date, ValuationPoint],
    valuation_date: date,
    current_total_market_value: Decimal | None,
    current_completeness: str,
) -> tuple[Decimal | None, dict[str, Any] | None]:
    """Compute cumulative TWR with end-of-day external cash-flow netting and boundary validation."""
    if current_completeness == "INCOMPLETE" or current_total_market_value is None:
        return None, None

    non_zero_flows = {
        d: amt for d, amt in daily_portfolio_flows.items() if d <= valuation_date and amt != _ZERO
    }
    if not non_zero_flows:
        return None, None

    d_first = min(non_zero_flows.keys())
    boundary_dates = sorted(set(non_zero_flows.keys()) | {valuation_date})

    # Validate every required boundary valuation date is present and complete/estimated.
    boundary_values: dict[date, Decimal] = {}
    for b_date in boundary_dates:
        if b_date == valuation_date:
            boundary_values[b_date] = current_total_market_value
        else:
            pt = historical_valuations.get(b_date)
            if (
                pt is None
                or pt.completeness_status == "INCOMPLETE"
                or pt.total_market_value is None
            ):
                return None, {
                    "code": "TWR_MISSING_BOUNDARY_VALUATION",
                    "missing_date": b_date.isoformat(),
                }
            boundary_values[b_date] = pt.total_market_value

    if len(boundary_dates) == 1:
        # Funded on valuation_date itself -> Day-0 TWR is 0.00000000.
        return _ZERO_RET, None

    twr_factor = _ONE
    v_prev = boundary_values[d_first]
    prev_date = d_first

    for b_date in boundary_dates[1:]:
        v_curr = boundary_values[b_date]
        cf_curr = non_zero_flows.get(b_date, _ZERO)
        if v_prev == _ZERO:
            # Portfolio was fully withdrawn; reset chain when re-funded.
            v_prev = v_curr
            prev_date = b_date
            continue
        if v_prev < _ZERO:
            return None, {
                "code": "TWR_NON_POSITIVE_START_VALUE",
                "date": prev_date.isoformat(),
            }
        numerator = CALC_CONTEXT.subtract(v_curr, cf_curr)
        sub_factor = CALC_CONTEXT.divide(numerator, v_prev)
        if sub_factor <= _ZERO:
            return None, {
                "code": "TWR_INVALID_SUBPERIOD_FACTOR",
                "date": b_date.isoformat(),
            }
        twr_factor = CALC_CONTEXT.multiply(twr_factor, sub_factor)
        v_prev = v_curr
        prev_date = b_date

    twr_cum = CALC_CONTEXT.subtract(twr_factor, _ONE)
    if not twr_cum.is_finite() or abs(twr_cum) > _MAX_RETURN_ABS:
        return None, {"code": "TWR_OUT_OF_RANGE"}
    return quantize_return(twr_cum, field_name="twr_cumulative"), None


def compute_mwr_cumulative(
    *,
    daily_portfolio_flows: dict[date, Decimal],
    valuation_date: date,
    total_market_value: Decimal | None,
    completeness_status: str,
) -> Decimal | None:
    """Compute cumulative Modified Dietz money-weighted return."""
    if completeness_status == "INCOMPLETE" or total_market_value is None:
        return None

    non_zero = {
        d: amt for d, amt in daily_portfolio_flows.items() if d <= valuation_date and amt != _ZERO
    }
    if not non_zero:
        return None

    d0 = min(non_zero.keys())
    total_days = (valuation_date - d0).days
    net_cf = sum(non_zero.values(), _ZERO)
    gain = CALC_CONTEXT.subtract(total_market_value, net_cf)

    if total_days == 0:
        if net_cf <= _ZERO:
            return None
        ret = CALC_CONTEXT.divide(gain, net_cf)
        return quantize_return(ret, field_name="mwr_cumulative") if abs(ret) <= _MAX_RETURN_ABS else None

    v_0 = non_zero.get(d0, _ZERO)
    weighted_sub = _ZERO
    for d, amt in non_zero.items():
        if d > d0:
            weight = CALC_CONTEXT.divide(Decimal((valuation_date - d).days), Decimal(total_days))
            weighted_sub = CALC_CONTEXT.add(weighted_sub, CALC_CONTEXT.multiply(amt, weight))

    denom = CALC_CONTEXT.add(v_0, weighted_sub)
    if denom <= _ZERO:
        return None
    ret = CALC_CONTEXT.divide(gain, denom)
    return quantize_return(ret, field_name="mwr_cumulative") if abs(ret) <= _MAX_RETURN_ABS else None


def compute_return_metrics(
    *,
    daily_portfolio_flows: dict[date, Decimal],
    historical_valuations: dict[date, ValuationPoint],
    valuation_date: date,
    total_market_value: Decimal | None,
    completeness_status: str,
) -> ReturnMetricsResult:
    """Compute XIRR, CAGR, TWR, and MWR consistently for a portfolio valuation."""
    if completeness_status == "INCOMPLETE" or total_market_value is None:
        return ReturnMetricsResult(
            xirr=None,
            cagr=None,
            twr_cumulative=None,
            mwr_cumulative=None,
            warnings=(),
        )

    warnings: list[dict[str, Any]] = []
    xirr_val, xirr_warn = compute_xirr(
        daily_portfolio_flows=daily_portfolio_flows,
        valuation_date=valuation_date,
        total_market_value=total_market_value,
        completeness_status=completeness_status,
    )
    if xirr_warn is not None:
        warnings.append(xirr_warn)

    cagr_val, cagr_warn = compute_cagr(
        daily_portfolio_flows=daily_portfolio_flows,
        valuation_date=valuation_date,
        total_market_value=total_market_value,
        completeness_status=completeness_status,
    )
    if cagr_warn is not None:
        warnings.append(cagr_warn)

    twr_val, twr_warn = compute_twr(
        daily_portfolio_flows=daily_portfolio_flows,
        historical_valuations=historical_valuations,
        valuation_date=valuation_date,
        current_total_market_value=total_market_value,
        current_completeness=completeness_status,
    )
    if twr_warn is not None:
        warnings.append(twr_warn)

    mwr_val = compute_mwr_cumulative(
        daily_portfolio_flows=daily_portfolio_flows,
        valuation_date=valuation_date,
        total_market_value=total_market_value,
        completeness_status=completeness_status,
    )

    return ReturnMetricsResult(
        xirr=xirr_val,
        cagr=cagr_val,
        twr_cumulative=twr_val,
        mwr_cumulative=mwr_val,
        warnings=tuple(warnings),
    )
