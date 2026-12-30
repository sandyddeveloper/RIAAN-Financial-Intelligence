"""Pure deterministic Decimal return-metrics engine (Stage 5).

Zero database I/O and zero binary float arithmetic.
Implements:
- XIRR (annualized money-weighted return via bracketed Newton-Raphson with bisection fallback)
- CAGR (single-initial-investment compound annual growth rate)
- TWR (time-weighted return with end-of-day external cash-flow netting and boundary validation)
- MWR (exact cumulative money-weighted return compounded from XIRR: (1 + XIRR)^(days/365) - 1)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from app.accounting.decimal_ctx import CALC_CONTEXT, quantize_return

_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWO = Decimal("2")
_HALF = Decimal("0.5")
_DAYS_PER_YEAR = Decimal("365")
_ZERO_RET = Decimal("0.00000000")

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
    """Compute annualized XIRR using bracketed Newton-Raphson with bisection fallback.

    Investor-perspective signs:
    - Portfolio inflow (deposit / external transfer-in) -> negative cash flow
    - Portfolio outflow (withdrawal / external transfer-out) -> positive cash flow
    - Terminal ``total_market_value`` on ``valuation_date`` -> positive cash flow

    Root-selection policy:
    - Scans ``[-0.9999, 100.0]`` to establish sign-changing brackets before iterating.
    - If multiple roots are detected across the domain, returns ``None`` with
      ``XIRR_MULTIPLE_ROOTS`` (per ``COST_BASIS_AND_PNL.md`` §6.1).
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

    # 1. Establish sign-changing bracket(s) across [-0.9999, 100.0] first.
    # For non-conventional cash flows (>1 sign change), also split any grid interval
    # where dNPV/dr changes sign (Rolle's theorem) so two roots inside one interval
    # (e.g. 11% and 19% inside [10%, 20%]) cannot hide behind same-sign endpoints.
    sign_changes = sum(
        1
        for i in range(len(investor_flows) - 1)
        if (investor_flows[i][1] > _ZERO) != (investor_flows[i + 1][1] > _ZERO)
    )
    probe_points: list[Decimal] = list(_XIRR_BRACKET_GRID)
    if sign_changes > 1:
        extra_pts = [Decimal(k) / Decimal("100") for k in range(-95, 200, 5)]
        probe_points = sorted(set(probe_points) | set(extra_pts))

    eval_points: list[tuple[Decimal, Decimal | None, Decimal | None]] = []
    for x in probe_points:
        res = _npv_and_deriv(scaled_flows, x)
        if res is None:
            eval_points.append((x, None, None))
        else:
            eval_points.append((x, res[0], res[1]))

    # If non-conventional, bisect any interval where derivative changes sign and insert turning point.
    if sign_changes > 1:
        turning_points: list[tuple[Decimal, Decimal | None, Decimal | None]] = []
        for i in range(len(eval_points) - 1):
            x_lo, _f_lo, d_lo = eval_points[i]
            x_hi, _f_hi, d_hi = eval_points[i + 1]
            if d_lo is not None and d_hi is not None and (d_lo * d_hi) < _ZERO:
                a, b, da = x_lo, x_hi, d_lo
                for _ in range(45):
                    mid = CALC_CONTEXT.divide(CALC_CONTEXT.add(a, b), _TWO)
                    m_res = _npv_and_deriv(scaled_flows, mid)
                    if m_res is None:
                        break
                    _, dm = m_res
                    if abs(dm) <= _XIRR_TOL or abs(b - a) <= Decimal("1e-12"):
                        turning_points.append((mid, m_res[0], dm))
                        break
                    if (da * dm) <= _ZERO:
                        b = mid
                    else:
                        a, da = mid, dm
                else:
                    mid = CALC_CONTEXT.divide(CALC_CONTEXT.add(a, b), _TWO)
                    m_res = _npv_and_deriv(scaled_flows, mid)
                    if m_res is not None:
                        turning_points.append((mid, m_res[0], m_res[1]))
        if turning_points:
            by_x = {pt[0]: pt for pt in eval_points}
            for pt in turning_points:
                by_x[pt[0]] = pt
            eval_points = [by_x[k] for k in sorted(by_x.keys())]

    exact_hits: list[Decimal] = []
    brackets: list[tuple[Decimal, Decimal, Decimal, Decimal]] = []

    for i in range(len(eval_points) - 1):
        x_lo, f_lo, _ = eval_points[i]
        x_hi, f_hi, _ = eval_points[i + 1]
        if f_lo is not None and abs(f_lo) <= tol:
            exact_hits.append(x_lo)
        if f_lo is not None and f_hi is not None and (f_lo * f_hi) < _ZERO:
            brackets.append((x_lo, x_hi, f_lo, f_hi))

    last_x, last_f, _ = eval_points[-1]
    if last_f is not None and abs(last_f) <= tol:
        exact_hits.append(last_x)

    if len(brackets) + len(exact_hits) > 1:
        return None, {"code": "XIRR_MULTIPLE_ROOTS"}

    if len(exact_hits) == 1 and not brackets:
        hit = exact_hits[0]
        if abs(hit) <= _MAX_RETURN_ABS:
            return quantize_return(hit, field_name="xirr"), None
        return None, {"code": "XIRR_OUT_OF_RANGE"}

    if not brackets:
        return None, {"code": "XIRR_NON_CONVERGENT"}

    # 2. Bracketed Newton-Raphson (rtsafe) strictly inside [lo, hi] with bisection fallback.
    lo, hi, f_lo, _f_hi = brackets[0]
    r = CALC_CONTEXT.divide(CALC_CONTEXT.add(lo, hi), _TWO)

    for _ in range(100):
        eval_res = _npv_and_deriv(scaled_flows, r)
        if eval_res is None:
            r = CALC_CONTEXT.divide(CALC_CONTEXT.add(lo, hi), _TWO)
            f_mid = _npv_only(scaled_flows, r)
            if f_mid is None:
                return None, {"code": "XIRR_NON_CONVERGENT"}
            if (f_lo * f_mid) <= _ZERO:
                hi = r
            else:
                lo, f_lo = r, f_mid
            continue

        npv, deriv = eval_res
        if abs(npv) <= tol:
            if abs(r) <= _MAX_RETURN_ABS:
                return quantize_return(r, field_name="xirr"), None
            return None, {"code": "XIRR_OUT_OF_RANGE"}

        # Tighten the bracket around the current iterate.
        if (f_lo * npv) <= _ZERO:
            hi = r
        else:
            lo, f_lo = r, npv

        bracket_width = CALC_CONTEXT.subtract(hi, lo)
        if bracket_width <= Decimal("1e-12"):
            mid = CALC_CONTEXT.divide(CALC_CONTEXT.add(lo, hi), _TWO)
            f_mid = _npv_only(scaled_flows, mid)
            if (
                f_mid is not None
                and abs(f_mid) <= max(tol, Decimal("1e-6"))
                and abs(mid) <= _MAX_RETURN_ABS
            ):
                return quantize_return(mid, field_name="xirr"), None
            return None, {"code": "XIRR_NON_CONVERGENT"}

        # Propose Newton step; accept only if strictly inside (lo, hi) and shrinking sufficiently.
        r_new: Decimal | None = None
        if deriv != _ZERO:
            candidate = CALC_CONTEXT.subtract(r, CALC_CONTEXT.divide(npv, deriv))
            if lo < candidate < hi and abs(candidate - r) < CALC_CONTEXT.multiply(
                _HALF, bracket_width
            ):
                r_new = candidate

        if r_new is None:
            r_new = CALC_CONTEXT.divide(CALC_CONTEXT.add(lo, hi), _TWO)

        r = r_new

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
        return _ZERO_RET, None

    twr_factor = _ONE
    v_prev = boundary_values[d_first]
    prev_date = d_first

    for b_date in boundary_dates[1:]:
        v_curr = boundary_values[b_date]
        cf_curr = non_zero_flows.get(b_date, _ZERO)
        if v_prev == _ZERO:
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
    xirr: Decimal | None,
) -> Decimal | None:
    """Compute cumulative Money-Weighted Return consistent with XIRR.

    For ``holding_days >= 1``: ``(1 + XIRR)^(holding_days / 365) - 1``.
    For Day-0 (``holding_days == 0``): ``(total_market_value - net_cf) / net_cf`` if ``net_cf > 0``.
    """
    if completeness_status == "INCOMPLETE" or total_market_value is None:
        return None

    non_zero = {
        d: amt for d, amt in daily_portfolio_flows.items() if d <= valuation_date and amt != _ZERO
    }
    if not non_zero:
        return None

    d0 = min(non_zero.keys())
    holding_days = (valuation_date - d0).days
    if holding_days == 0:
        net_cf = sum(non_zero.values(), _ZERO)
        if net_cf <= _ZERO:
            return None
        gain = CALC_CONTEXT.subtract(total_market_value, net_cf)
        ret = CALC_CONTEXT.divide(gain, net_cf)
        return (
            quantize_return(ret, field_name="mwr_cumulative")
            if abs(ret) <= _MAX_RETURN_ABS
            else None
        )

    if xirr is None:
        return None
    base = CALC_CONTEXT.add(_ONE, xirr)
    if base <= _ZERO:
        return None
    exponent = CALC_CONTEXT.divide(Decimal(holding_days), _DAYS_PER_YEAR)
    mwr = CALC_CONTEXT.subtract(CALC_CONTEXT.power(base, exponent), _ONE)
    if not mwr.is_finite() or abs(mwr) > _MAX_RETURN_ABS:
        return None
    return quantize_return(mwr, field_name="mwr_cumulative")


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
        xirr=xirr_val,
    )

    return ReturnMetricsResult(
        xirr=xirr_val,
        cagr=cagr_val,
        twr_cumulative=twr_val,
        mwr_cumulative=mwr_val,
        warnings=tuple(warnings),
    )
