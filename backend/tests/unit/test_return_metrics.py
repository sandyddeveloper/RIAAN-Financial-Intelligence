"""Unit tests for Stage 5 Return Metrics (XIRR, CAGR, TWR, MWR)."""

from __future__ import annotations

from datetime import date
from decimal import Context, Decimal

import pytest
from app.accounting.services.return_metrics import (
    ValuationPoint,
    _eval_u_enclosure,
    _npv_only,
    compute_cagr,
    compute_mwr_cumulative,
    compute_return_metrics,
    compute_twr,
    compute_xirr,
)

pytestmark = pytest.mark.unit


def test_xirr_lump_sum_sip_negative_and_zero_return() -> None:
    # Exact 1-year 20% gain -> XIRR = 0.20000000
    r_20, w_20 = compute_xirr(
        daily_portfolio_flows={date(2025, 1, 1): Decimal("100000")},
        valuation_date=date(2026, 1, 1),
        total_market_value=Decimal("120000"),
        completeness_status="COMPLETE",
    )
    assert w_20 is None
    assert r_20 == Decimal("0.20000000")

    # Negative 50% return over 365 days -> XIRR = -0.50000000
    r_neg, w_neg = compute_xirr(
        daily_portfolio_flows={date(2025, 1, 1): Decimal("100000")},
        valuation_date=date(2026, 1, 1),
        total_market_value=Decimal("50000"),
        completeness_status="COMPLETE",
    )
    assert w_neg is None
    assert r_neg == Decimal("-0.50000000")

    # Zero return -> XIRR = 0.00000000
    r_zero, w_zero = compute_xirr(
        daily_portfolio_flows={date(2025, 1, 1): Decimal("100000")},
        valuation_date=date(2026, 1, 1),
        total_market_value=Decimal("100000"),
        completeness_status="COMPLETE",
    )
    assert w_zero is None
    assert r_zero == Decimal("0.00000000")

    # Multi-flow SIP + partial withdrawal: verify exact Decimal NPV(r) ~ 0
    flows = {
        date(2025, 1, 1): Decimal("50000"),
        date(2025, 4, 1): Decimal("30000"),
        date(2025, 7, 1): Decimal("-10000"),  # withdrawal
        date(2025, 10, 1): Decimal("20000"),
    }
    r_sip, w_sip = compute_xirr(
        daily_portfolio_flows=flows,
        valuation_date=date(2026, 1, 1),
        total_market_value=Decimal("108000"),
        completeness_status="COMPLETE",
    )
    assert w_sip is None
    assert r_sip is not None
    assert Decimal("0.15") < r_sip < Decimal("0.35")
    d0 = date(2025, 1, 1)
    scaled = [
        (Decimal((d - d0).days) / Decimal("365"), -amt) for d, amt in sorted(flows.items())
    ] + [(Decimal("365") / Decimal("365"), Decimal("108000"))]
    npv = _npv_only(scaled, r_sip)
    assert npv is not None and abs(npv) < Decimal("0.01")


def test_xirr_edge_cases_return_none_safely() -> None:
    # Holding period < 1 day
    r_lt1, w_lt1 = compute_xirr(
        daily_portfolio_flows={date(2026, 1, 1): Decimal("100000")},
        valuation_date=date(2026, 1, 1),
        total_market_value=Decimal("100000"),
        completeness_status="COMPLETE",
    )
    assert r_lt1 is None
    assert w_lt1 is not None and w_lt1["code"] == "XIRR_HOLDING_PERIOD_LT_1_DAY"

    # Same-sign flows (all outflows, terminal value = 0)
    r_same, w_same = compute_xirr(
        daily_portfolio_flows={
            date(2025, 1, 1): Decimal("50000"),
            date(2025, 6, 1): Decimal("50000"),
        },
        valuation_date=date(2026, 1, 1),
        total_market_value=Decimal("0"),
        completeness_status="COMPLETE",
    )
    assert r_same is None
    assert w_same is not None and w_same["code"] == "XIRR_NO_SIGN_CHANGE"

    # Multiple roots (non-conventional flows: -1000 @ t=0, +2300 @ t=1yr, -1320 @ t=2yr -> roots 10% and 20%)
    r_mult, w_mult = compute_xirr(
        daily_portfolio_flows={
            date(2024, 1, 2): Decimal("1000"),
            date(2025, 1, 1): Decimal("-2300"),
            date(2026, 1, 1): Decimal("1320"),
        },
        valuation_date=date(2026, 1, 1),
        total_market_value=Decimal("0"),
        completeness_status="COMPLETE",
    )
    assert r_mult is None
    assert w_mult is not None and w_mult["code"] == "XIRR_MULTIPLE_ROOTS"

    # Multiple roots strictly inside the SAME grid interval [10%, 20%]:
    # -1000 @ t=0, +2300 @ t=1yr, -1320.90 @ t=2yr -> roots 11% and 19% (same NPV sign at 10% and 20%).
    r_inner, w_inner = compute_xirr(
        daily_portfolio_flows={
            date(2024, 1, 2): Decimal("1000"),
            date(2025, 1, 1): Decimal("-2300"),
            date(2026, 1, 1): Decimal("1320.90"),
        },
        valuation_date=date(2026, 1, 1),
        total_market_value=Decimal("0"),
        completeness_status="COMPLETE",
    )
    assert r_inner is None
    assert w_inner is not None and w_inner["code"] == "XIRR_MULTIPLE_ROOTS"

    # Tightly clustered roots (11.00% and 11.01%: -1000, +2220.10, -1232.211)
    r_clust, w_clust = compute_xirr(
        daily_portfolio_flows={
            date(2024, 1, 2): Decimal("1000"),
            date(2025, 1, 1): Decimal("-2220.10"),
            date(2026, 1, 1): Decimal("1232.211"),
        },
        valuation_date=date(2026, 1, 1),
        total_market_value=Decimal("0"),
        completeness_status="COMPLETE",
    )
    assert r_clust is None
    assert w_clust is not None and w_clust["code"] == "XIRR_MULTIPLE_ROOTS"

    # Four alternating cash flows with roots at 10%, 20%, and 300% (above 195%)
    r_four, w_four = compute_xirr(
        daily_portfolio_flows={
            date(2023, 1, 2): Decimal("1000"),
            date(2024, 1, 2): Decimal("-6300"),
            date(2025, 1, 1): Decimal("10520"),
            date(2026, 1, 1): Decimal("-5280"),
        },
        valuation_date=date(2026, 1, 1),
        total_market_value=Decimal("0"),
        completeness_status="COMPLETE",
    )
    assert r_four is None
    assert w_four is not None and w_four["code"] == "XIRR_MULTIPLE_ROOTS"


def test_interval_enclosure_is_outward_rounded_against_100_digit_reference() -> None:
    """Verify outward-rounded _eval_u_enclosure always contains the 100-digit exact value."""
    hi_ctx = Context(prec=100)
    t1 = Decimal("73") / Decimal("365")
    t2 = Decimal("219") / Decimal("365")
    t3 = Decimal("500") / Decimal("365")
    pos_terms = [(t1, Decimal("2300.123456"), Decimal("2300.123456")), (t3, Decimal("500.654321"), Decimal("500.654321"))]
    neg_terms = [(Decimal("0"), Decimal("1000"), Decimal("1000")), (t2, Decimal("1800.777777"), Decimal("1800.777777"))]

    # 1. Exact point [u, u]: enclosure must contain 100-digit evaluation at u.
    u = Decimal("1") / Decimal("1.137")
    enc = _eval_u_enclosure(pos_terms, neg_terms, u, u)
    assert enc is not None
    enc_lo, enc_hi = enc

    exact_at_u = hi_ctx.subtract(
        hi_ctx.subtract(
            hi_ctx.add(
                hi_ctx.multiply(pos_terms[0][1], hi_ctx.power(u, t1)),
                hi_ctx.multiply(pos_terms[1][1], hi_ctx.power(u, t3)),
            ),
            neg_terms[0][1],
        ),
        hi_ctx.multiply(neg_terms[1][1], hi_ctx.power(u, t2)),
    )
    assert enc_lo <= exact_at_u <= enc_hi
    assert enc_lo < enc_hi

    # 2. Outward-rounded [u_lo, u_hi] around 1/1.137: enclosure must contain 100-digit exact value at 1/1.137.
    from app.accounting.services.return_metrics import _CEIL_CTX, _FLOOR_CTX

    u_lo = _FLOOR_CTX.divide(Decimal("1"), Decimal("1.137"))
    u_hi = _CEIL_CTX.divide(Decimal("1"), Decimal("1.137"))
    enc2 = _eval_u_enclosure(pos_terms, neg_terms, u_lo, u_hi)
    assert enc2 is not None
    exact_u = hi_ctx.divide(Decimal("1"), Decimal("1.137"))
    exact_val = hi_ctx.subtract(
        hi_ctx.subtract(
            hi_ctx.add(
                hi_ctx.multiply(pos_terms[0][1], hi_ctx.power(exact_u, t1)),
                hi_ctx.multiply(pos_terms[1][1], hi_ctx.power(exact_u, t3)),
            ),
            neg_terms[0][1],
        ),
        hi_ctx.multiply(neg_terms[1][1], hi_ctx.power(exact_u, t2)),
    )
    assert enc2[0] <= exact_val <= enc2[1]

    # 3. Domain boundary, extreme exponents, and large-sum cancellation checks vs 100-digit reference.
    from app.accounting.services.return_metrics import _U_MAX, _U_MIN

    extreme_cases = [
        # (u_lo, u_hi, pos_terms, neg_terms)
        (
            _U_MIN,
            _U_MIN + Decimal("1e-6"),
            [(Decimal("1") / Decimal("3650"), Decimal("1000000000.123456"), Decimal("1000000000.123456")), (Decimal("50"), Decimal("12.34"), Decimal("12.34"))],
            [(Decimal("0"), Decimal("1000000000.000000"), Decimal("1000000000.000000")), (Decimal("25.5"), Decimal("9.87"), Decimal("9.87"))],
        ),
        (
            _U_MAX - Decimal("1"),
            _U_MAX,
            [(Decimal("0.00273972602739726"), Decimal("500000000"), Decimal("500000000")), (Decimal("2"), Decimal("100"), Decimal("100"))],
            [(Decimal("0"), Decimal("500000000"), Decimal("500000000")), (Decimal("3.75"), Decimal("250"), Decimal("250"))],
        ),
    ]
    for u_a, u_b, p_terms, n_terms in extreme_cases:
        e_res = _eval_u_enclosure(p_terms, n_terms, u_a, u_b)
        assert e_res is not None
        for u_sample in (u_a, (u_a + u_b) / Decimal("2"), u_b):
            pos_exact = Decimal("0")
            for t_y, c, _ in p_terms:
                pos_exact = hi_ctx.add(pos_exact, hi_ctx.multiply(c, hi_ctx.power(u_sample, t_y)))
            neg_exact = Decimal("0")
            for t_y, c, _ in n_terms:
                neg_exact = hi_ctx.add(neg_exact, hi_ctx.multiply(c, hi_ctx.power(u_sample, t_y)))
            ref_val = hi_ctx.subtract(pos_exact, neg_exact)
            assert e_res[0] <= ref_val <= e_res[1]

    # 4. Derivative coefficient cf * t requiring >34 significant digits must remain enclosed.
    cf_big = Decimal("123456789012345678.901234567891")  # 30 digits
    t_frac = Decimal("123") / Decimal("365")  # 28 digits -> product needs >34 digits
    d_pos_terms = [(t_frac, _FLOOR_CTX.multiply(cf_big, t_frac), _CEIL_CTX.multiply(cf_big, t_frac))]
    d_neg_terms = [(t2, _FLOOR_CTX.multiply(cf_big, t2), _CEIL_CTX.multiply(cf_big, t2))]
    d_enc = _eval_u_enclosure(d_pos_terms, d_neg_terms, u_lo, u_hi)
    assert d_enc is not None
    d_exact = hi_ctx.subtract(
        hi_ctx.multiply(hi_ctx.multiply(cf_big, t_frac), hi_ctx.power(exact_u, t_frac)),
        hi_ctx.multiply(hi_ctx.multiply(cf_big, t2), hi_ctx.power(exact_u, t2)),
    )
    assert d_enc[0] <= d_exact <= d_enc[1]

    # 5. Boundary u immediately below 1 (where ceil(u * scale) == 1 while floor(u * scale) < 1).
    from app.accounting.services.return_metrics import _ln_enclosure, _pow_ceil, _pow_floor

    for u_near_1 in (
        Decimal("0.99999999999999999999999999999999999"),
        Decimal("0.49999999999999999999999999999999999"),
    ):
        ln_lo, ln_hi = _ln_enclosure(u_near_1)
        ln_exact = hi_ctx.ln(u_near_1)
        assert ln_lo <= ln_exact <= ln_hi
        assert ln_lo < Decimal("0")

        p_lo = _pow_floor(u_near_1, t1)
        p_hi = _pow_ceil(u_near_1, t1)
        p_exact = hi_ctx.power(u_near_1, t1)
        assert p_lo <= p_exact <= p_hi
        assert p_lo < Decimal("1")


def test_endpoint_sign_certification_handles_near_zero_sign_flip_conservatively() -> None:
    """Endpoint near zero where 34-digit CALC_CONTEXT and 100-digit reference disagree in sign."""
    from app.accounting.services.return_metrics import (
        _XIRR_MAX,
        _certify_r_endpoint_sign,
        _isolate_xirr_brackets,
    )

    hi_ctx = Context(prec=100)
    t_frac = Decimal("123") / Decimal("365")
    # Between 34-digit 101^t (...699) and 100-digit 101^t (...6994709...)
    c1_between = Decimal("4.7361870556360309015515629878396992")
    scaled_flows = [(Decimal("0"), Decimal("-1")), (t_frac, c1_between)]

    # Verify 34-digit _npv_only collapses to exact 0 while 100-digit reference is strictly negative
    npv_34 = _npv_only(scaled_flows, _XIRR_MAX)
    u_100 = hi_ctx.divide(Decimal("1"), Decimal("101"))
    npv_100 = hi_ctx.add(Decimal("-1"), hi_ctx.multiply(c1_between, hi_ctx.power(u_100, t_frac)))
    assert npv_34 is not None and npv_34 == Decimal("0")
    assert npv_100 < Decimal("0")

    f_pos = [(t_frac, c1_between, c1_between)]
    f_neg = [(Decimal("0"), Decimal("1"), Decimal("1"))]
    sign_res, _ = _certify_r_endpoint_sign(f_pos, f_neg, _XIRR_MAX)
    assert sign_res == "CONTAINS_ZERO"

    # When tol is tighter than endpoint uncertainty, isolation returns XIRR_ENDPOINT_UNCERTAIN
    brackets, warn = _isolate_xirr_brackets(
        scaled_flows, sign_changes=1, tol=Decimal("1e-36")
    )
    assert brackets == []
    assert warn is not None and warn["code"] == "XIRR_ENDPOINT_UNCERTAIN"


def test_cagr_single_initial_investment_rule() -> None:
    # 2-year 1.44x -> CAGR = 0.20000000
    cagr, warn = compute_cagr(
        daily_portfolio_flows={date(2024, 1, 2): Decimal("100000")},
        valuation_date=date(2026, 1, 1),  # 730 days
        total_market_value=Decimal("144000"),
        completeness_status="COMPLETE",
    )
    assert warn is None
    assert cagr == Decimal("0.20000000")

    # Multiple external cash-flow dates -> CAGR must be None
    cagr_multi, warn_multi = compute_cagr(
        daily_portfolio_flows={
            date(2025, 1, 1): Decimal("100000"),
            date(2025, 6, 1): Decimal("50000"),
        },
        valuation_date=date(2026, 1, 1),
        total_market_value=Decimal("180000"),
        completeness_status="COMPLETE",
    )
    assert cagr_multi is None
    assert warn_multi is not None
    assert warn_multi["code"] == "CAGR_REQUIRES_SINGLE_INITIAL_INVESTMENT"


def test_twr_chain_linking_boundary_validation_and_full_withdrawal() -> None:
    # Day 0: 10,000; Day 10: +10% (11,000) + EOD deposit 5,000 -> 16,000; Day 20: +20% -> 19,200
    flows = {
        date(2026, 1, 1): Decimal("10000"),
        date(2026, 1, 11): Decimal("5000"),
    }
    hist = {
        date(2026, 1, 1): ValuationPoint(date(2026, 1, 1), Decimal("10000"), "COMPLETE"),
        date(2026, 1, 11): ValuationPoint(date(2026, 1, 11), Decimal("16000"), "COMPLETE"),
    }
    twr, warn = compute_twr(
        daily_portfolio_flows=flows,
        historical_valuations=hist,
        valuation_date=date(2026, 1, 21),
        current_total_market_value=Decimal("19200"),
        current_completeness="COMPLETE",
    )
    assert warn is None
    assert twr == Decimal("0.32000000")

    # Missing boundary valuation on 2026-01-11 -> None + warning
    twr_miss, warn_miss = compute_twr(
        daily_portfolio_flows=flows,
        historical_valuations={
            date(2026, 1, 1): ValuationPoint(date(2026, 1, 1), Decimal("10000"), "COMPLETE")
        },
        valuation_date=date(2026, 1, 21),
        current_total_market_value=Decimal("19200"),
        current_completeness="COMPLETE",
    )
    assert twr_miss is None
    assert warn_miss is not None
    assert warn_miss["code"] == "TWR_MISSING_BOUNDARY_VALUATION"
    assert warn_miss["missing_date"] == "2026-01-11"

    # Full withdrawal on 2026-01-11 (+10% gain, then withdraw 11,000 -> V=0), re-fund 20,000 on 2026-01-15, +20% -> 24,000
    flows_fw = {
        date(2026, 1, 1): Decimal("10000"),
        date(2026, 1, 11): Decimal("-11000"),
        date(2026, 1, 15): Decimal("20000"),
    }
    hist_fw = {
        date(2026, 1, 1): ValuationPoint(date(2026, 1, 1), Decimal("10000"), "COMPLETE"),
        date(2026, 1, 11): ValuationPoint(date(2026, 1, 11), Decimal("0"), "COMPLETE"),
        date(2026, 1, 15): ValuationPoint(date(2026, 1, 15), Decimal("20000"), "COMPLETE"),
    }
    twr_fw, warn_fw = compute_twr(
        daily_portfolio_flows=flows_fw,
        historical_valuations=hist_fw,
        valuation_date=date(2026, 1, 25),
        current_total_market_value=Decimal("24000"),
        current_completeness="COMPLETE",
    )
    assert warn_fw is None
    assert twr_fw == Decimal("0.32000000")


def test_incomplete_valuation_clears_all_return_metrics_and_mwr_dietz() -> None:
    res = compute_return_metrics(
        daily_portfolio_flows={date(2025, 1, 1): Decimal("100000")},
        historical_valuations={
            date(2025, 1, 1): ValuationPoint(date(2025, 1, 1), Decimal("100000"), "COMPLETE")
        },
        valuation_date=date(2026, 1, 1),
        total_market_value=None,
        completeness_status="INCOMPLETE",
    )
    assert res.xirr is None
    assert res.cagr is None
    assert res.twr_cumulative is None
    assert res.mwr_cumulative is None

    # Irregular multi-flow MWR must equal (1 + XIRR)^(days/365) - 1, not Modified Dietz.
    irr_flows = {
        date(2025, 1, 1): Decimal("100000"),
        date(2025, 3, 15): Decimal("50000"),   # +73 days
        date(2025, 8, 8): Decimal("-30000"),   # +219 days
    }
    res_irr = compute_return_metrics(
        daily_portfolio_flows=irr_flows,
        historical_valuations={},
        valuation_date=date(2026, 5, 16),  # 500 days
        total_market_value=Decimal("160000"),
        completeness_status="COMPLETE",
    )
    assert res_irr.xirr is not None
    assert res_irr.mwr_cumulative is not None
    expected_mwr = (
        (Decimal("1") + res_irr.xirr) ** (Decimal("500") / Decimal("365")) - Decimal("1")
    ).quantize(Decimal("0.00000001"))
    assert res_irr.mwr_cumulative == expected_mwr
    # Confirm Modified Dietz (which would be (160000-120000)/(100000+50000*(427/500)-30000*(281/500)) = 0.31787663) differs.
    assert res_irr.mwr_cumulative != Decimal("0.31787663")

    # Day-0 funded MWR = 0.00000000
    mwr_day0 = compute_mwr_cumulative(
        daily_portfolio_flows={date(2026, 1, 1): Decimal("100000")},
        valuation_date=date(2026, 1, 1),
        total_market_value=Decimal("100000"),
        completeness_status="COMPLETE",
        xirr=None,
    )
    assert mwr_day0 == Decimal("0.00000000")
