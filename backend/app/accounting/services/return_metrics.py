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
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Context, Decimal, InvalidOperation
from typing import Any

from app.accounting.decimal_ctx import CALC_CONTEXT, quantize_return

_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWO = Decimal("2")
_HALF = Decimal("0.5")
_DAYS_PER_YEAR = Decimal("365")
_ZERO_RET = Decimal("0.00000000")

_FLOOR_CTX = Context(prec=34, rounding=ROUND_FLOOR)
_CEIL_CTX = Context(prec=34, rounding=ROUND_CEILING)
_HI_POW_CTX = Context(prec=60, rounding=ROUND_HALF_EVEN)
_POW_ERR_LO = Decimal("0.9999999999999999999999999999999999999999")  # 1 - 1e-40
_POW_ERR_HI = Decimal("1.0000000000000000000000000000000000000001")  # 1 + 1e-40

_XIRR_TOL = Decimal("1e-10")
_XIRR_MIN = Decimal("-0.9999")
_XIRR_MAX = Decimal("100.0")
_U_MIN = _FLOOR_CTX.divide(_ONE, CALC_CONTEXT.add(_ONE, _XIRR_MAX))  # <= 1 / 101
_U_MAX = _CEIL_CTX.divide(_ONE, CALC_CONTEXT.add(_ONE, _XIRR_MIN))  # >= 10000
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


def _int_pow_directed(u: Decimal, n: int, ctx: Context) -> Decimal:
    """Exact repeated-squaring u^n under a directed-rounding Context (strictly IEEE-754 rounded)."""
    result = _ONE
    base = ctx.plus(u)
    exp = n
    while exp > 0:
        if exp & 1:
            result = ctx.multiply(result, base)
        exp >>= 1
        if exp > 0:
            base = ctx.multiply(base, base)
    return result


def _pow_floor(u: Decimal, t: Decimal) -> Decimal:
    """Outward lower bound on u^t.

    Integer exponents use exact repeated squaring under ``ROUND_FLOOR``.
    Fractional exponents evaluate at 60-digit precision and widen downward by
    relative margin ``1e-40`` (18+ orders of magnitude above 60-digit ULP error)
    before rounding toward -infinity.
    """
    if t == _ZERO:
        return _ONE
    if t == _ONE:
        return _FLOOR_CTX.plus(u)
    if t == t.to_integral_value() and t > _ZERO:
        return _int_pow_directed(u, int(t), _FLOOR_CTX)
    y = _HI_POW_CTX.power(u, t)
    return _FLOOR_CTX.multiply(y, _POW_ERR_LO)


def _pow_ceil(u: Decimal, t: Decimal) -> Decimal:
    """Outward upper bound on u^t.

    Integer exponents use exact repeated squaring under ``ROUND_CEILING``.
    Fractional exponents evaluate at 60-digit precision and widen upward by
    relative margin ``1e-40`` (18+ orders of magnitude above 60-digit ULP error)
    before rounding toward +infinity.
    """
    if t == _ZERO:
        return _ONE
    if t == _ONE:
        return _CEIL_CTX.plus(u)
    if t == t.to_integral_value() and t > _ZERO:
        return _int_pow_directed(u, int(t), _CEIL_CTX)
    y = _HI_POW_CTX.power(u, t)
    return _CEIL_CTX.multiply(y, _POW_ERR_HI)


def _eval_u_enclosure(
    pos_terms: list[tuple[Decimal, Decimal]],
    neg_terms: list[tuple[Decimal, Decimal]],
    u_lo: Decimal,
    u_hi: Decimal,
) -> tuple[Decimal, Decimal] | None:
    """Return outward-rounded [min, max] enclosure of sum(pos*u^t) - sum(neg*u^t) on [u_lo, u_hi].

    Every lower-bound operation rounds toward -infinity (``ROUND_FLOOR``) and every
    upper-bound operation rounds toward +infinity (``ROUND_CEILING``).
    """
    try:
        p_lo = _ZERO
        p_hi = _ZERO
        for t_years, coeff in pos_terms:
            p_lo = _FLOOR_CTX.add(p_lo, _FLOOR_CTX.multiply(coeff, _pow_floor(u_lo, t_years)))
            p_hi = _CEIL_CTX.add(p_hi, _CEIL_CTX.multiply(coeff, _pow_ceil(u_hi, t_years)))
        n_lo = _ZERO
        n_hi = _ZERO
        for t_years, coeff in neg_terms:
            n_lo = _FLOOR_CTX.add(n_lo, _FLOOR_CTX.multiply(coeff, _pow_floor(u_lo, t_years)))
            n_hi = _CEIL_CTX.add(n_hi, _CEIL_CTX.multiply(coeff, _pow_ceil(u_hi, t_years)))
        return _FLOOR_CTX.subtract(p_lo, n_hi), _CEIL_CTX.subtract(p_hi, n_lo)
    except (InvalidOperation, ZeroDivisionError):
        return None


def _isolate_xirr_brackets(
    scaled_flows: list[tuple[Decimal, Decimal]],
    *,
    sign_changes: int,
    tol: Decimal,
) -> tuple[list[tuple[Decimal, Decimal, Decimal, Decimal]], dict[str, Any] | None]:
    """Isolate all roots in [-0.9999, 100.0] using exact interval enclosure on u = 1/(1+r).

    For conventional cash flows (``sign_changes <= 1``), Descartes' Rule of Signs guarantees
    at most one real root in ``(-1, +inf)``. For non-conventional flows (``sign_changes > 1``),
    recursive interval branch-and-bound on ``f(u)`` and ``u * f'(u)`` isolates every monotonic
    root-bearing sub-interval without finite-grid blind spots.
    """
    if sign_changes <= 1:
        f_lo = _npv_only(scaled_flows, _XIRR_MIN)
        f_hi = _npv_only(scaled_flows, _XIRR_MAX)
        if f_lo is not None and abs(f_lo) <= tol:
            return [(_XIRR_MIN, _XIRR_MIN, f_lo, f_lo)], None
        if f_hi is not None and abs(f_hi) <= tol:
            return [(_XIRR_MAX, _XIRR_MAX, f_hi, f_hi)], None
        if f_lo is not None and f_hi is not None and (f_lo * f_hi) < _ZERO:
            return [(_XIRR_MIN, _XIRR_MAX, f_lo, f_hi)], None
        return [], {"code": "XIRR_NON_CONVERGENT"}

    # Split f(u) = sum(cf * u^t) and g1(u) = u * f'(u) = sum(cf * t * u^t) into positive/negative terms.
    f_pos = [(t, cf) for t, cf in scaled_flows if cf > _ZERO]
    f_neg = [(t, -cf) for t, cf in scaled_flows if cf < _ZERO]
    d_pos = [(t, CALC_CONTEXT.multiply(cf, t)) for t, cf in scaled_flows if cf > _ZERO and t > _ZERO]
    d_neg = [(t, CALC_CONTEXT.multiply(-cf, t)) for t, cf in scaled_flows if cf < _ZERO and t > _ZERO]

    isolated_r_brackets: list[tuple[Decimal, Decimal, Decimal, Decimal]] = []
    stack: list[tuple[Decimal, Decimal]] = [(_U_MIN, _U_MAX)]
    max_iters = 600
    iters = 0

    while stack:
        iters += 1
        if iters > max_iters:
            return [], {"code": "XIRR_MULTIPLE_ROOTS"}
        u_lo, u_hi = stack.pop()

        f_enc = _eval_u_enclosure(f_pos, f_neg, u_lo, u_hi)
        if f_enc is None:
            return [], {"code": "XIRR_MULTIPLE_ROOTS"}
        if f_enc[0] > tol or f_enc[1] < -tol:
            continue  # Mathematically guaranteed 0 roots in [u_lo, u_hi].

        d_enc = _eval_u_enclosure(d_pos, d_neg, u_lo, u_hi)
        if d_enc is not None and (d_enc[0] > _ZERO or d_enc[1] < _ZERO):
            # Mathematically guaranteed strictly monotonic -> at most 1 root in [u_lo, u_hi].
            r_lo = _FLOOR_CTX.subtract(_FLOOR_CTX.divide(_ONE, u_hi), _ONE)
            r_hi = _CEIL_CTX.subtract(_CEIL_CTX.divide(_ONE, u_lo), _ONE)
            f_r_lo = _npv_only(scaled_flows, r_lo)
            f_r_hi = _npv_only(scaled_flows, r_hi)
            if f_r_lo is not None and abs(f_r_lo) <= tol:
                isolated_r_brackets.append((r_lo, r_lo, f_r_lo, f_r_lo))
            elif f_r_hi is not None and abs(f_r_hi) <= tol:
                isolated_r_brackets.append((r_hi, r_hi, f_r_hi, f_r_hi))
            elif f_r_lo is not None and f_r_hi is not None and (f_r_lo * f_r_hi) < _ZERO:
                isolated_r_brackets.append((r_lo, r_hi, f_r_lo, f_r_hi))
            if len(isolated_r_brackets) > 1:
                return [], {"code": "XIRR_MULTIPLE_ROOTS"}
            continue

        # Not yet pruned or certified monotonic: subdivide.
        if CALC_CONTEXT.subtract(u_hi, u_lo) <= CALC_CONTEXT.multiply(
            Decimal("1e-12"), max(_ONE, u_lo)
        ):
            return [], {"code": "XIRR_MULTIPLE_ROOTS"}
        u_mid = CALC_CONTEXT.divide(CALC_CONTEXT.add(u_lo, u_hi), _TWO)
        stack.append((u_mid, u_hi))
        stack.append((u_lo, u_mid))

    if not isolated_r_brackets:
        return [], {"code": "XIRR_NON_CONVERGENT"}
    if len(isolated_r_brackets) > 1:
        return [], {"code": "XIRR_MULTIPLE_ROOTS"}
    return isolated_r_brackets, None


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
    - Uses exact interval-arithmetic root isolation on ``[-0.9999, 100.0]``.
    - If multiple roots are detected (or uniqueness cannot be certified), returns
      ``None`` with ``XIRR_MULTIPLE_ROOTS`` (per ``COST_BASIS_AND_PNL.md`` §6.1).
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

    sign_changes = sum(
        1
        for i in range(len(investor_flows) - 1)
        if (investor_flows[i][1] > _ZERO) != (investor_flows[i + 1][1] > _ZERO)
    )
    brackets, iso_warn = _isolate_xirr_brackets(
        scaled_flows, sign_changes=sign_changes, tol=tol
    )
    if iso_warn is not None:
        return None, iso_warn

    # 2. Bracketed Newton-Raphson (rtsafe) strictly inside [lo, hi] with bisection fallback.
    lo, hi, f_lo, _f_hi = brackets[0]
    if lo == hi:
        if abs(lo) <= _MAX_RETURN_ABS:
            return quantize_return(lo, field_name="xirr"), None
        return None, {"code": "XIRR_OUT_OF_RANGE"}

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
