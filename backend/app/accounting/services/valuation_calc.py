"""Pure deterministic Decimal calculation engine for Market Valuation (Stage 2).

Zero database I/O and zero binary float arithmetic.
Implements:
- Unadjusted price freshness classification (with explicit ``valuation_mode`` for ``SPOT``)
- Independent directional & inverse-derived FX resolution and freshness
- Open-position market valuation vs. closed-position realized P&L retention
- Portfolio completeness classification (``COMPLETE`` / ``ESTIMATED`` / ``INCOMPLETE``)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from app.accounting.decimal_ctx import (
    CALC_CONTEXT,
    quantize_fiat,
    quantize_price,
    quantize_qty,
    quantize_rate,
    round_half_even_6,
)
from app.accounting.errors import InvalidFinancialValueError

ValuationMode = Literal["daily_snapshot", "live"]
FreshnessLiteral = Literal["FRESH", "DELAYED", "STALE", "MISSING"]
CompletenessLiteral = Literal["COMPLETE", "ESTIMATED", "INCOMPLETE"]

_ZERO_FIAT = Decimal("0.000000")
_ZERO_QTY = Decimal("0.000000000000")
_ONE_RATE = Decimal("1.0000000000")
_ONE_PRICE = Decimal("1.0000000000")


def _business_days_between(earlier: date, later: date) -> int:
    """Count Mon-Fri business days elapsed from ``earlier`` (exclusive) to ``later`` (inclusive)."""
    if later <= earlier:
        return 0
    days = 0
    cur = earlier + timedelta(days=1)
    while cur <= later:
        if cur.weekday() < 5:
            days += 1
        cur += timedelta(days=1)
    return days


@dataclass(frozen=True)
class PriceCandidate:
    """Minimal pure snapshot of an unadjusted ``PriceHistory`` row."""

    instrument_id: UUID
    provider_code: str
    price_date: date
    price_timestamp: datetime
    price_type: str
    close_price: Decimal
    currency: str
    is_adjusted: bool = False


@dataclass(frozen=True)
class FxCandidate:
    """Minimal pure snapshot of a directional ``CurrencyExchangeRate`` row."""

    base_currency: str
    quote_currency: str
    rate: Decimal
    rate_date: date
    rate_timestamp: datetime
    rate_type: str
    provider_code: str


@dataclass(frozen=True)
class ResolvedFx:
    """Resolved FX conversion result with explicit direction, rate type, and freshness."""

    from_currency: str
    to_currency: str
    rate_used: Decimal | None
    rate_type: str | None
    rate_date: date | None
    rate_timestamp: datetime | None
    provider_code: str | None
    freshness: FreshnessLiteral
    warning: dict[str, Any] | None = None


@dataclass(frozen=True)
class HoldingInput:
    """Account/instrument snapshot input for valuation calculation."""

    account_id: UUID
    instrument_id: UUID
    symbol: str
    asset_group: str
    valuation_basis: str
    native_currency: str
    quantity: Decimal
    cost_basis_native: Decimal
    cost_basis_base: Decimal
    realized_pnl_cum_base: Decimal
    default_stale_hours: int = 48
    max_lookback_days: int = 7


@dataclass(frozen=True)
class ValuedHolding:
    """Deterministic per-holding valuation attribution result."""

    account_id: UUID
    instrument_id: UUID
    symbol: str
    asset_group: str
    quantity: Decimal
    native_currency: str
    base_currency: str
    market_price_native: Decimal | None
    price_source: str | None
    price_type: str | None
    price_date: date | None
    price_timestamp: datetime | None
    is_adjusted: bool
    price_freshness: FreshnessLiteral
    fx_rate_used: Decimal | None
    fx_rate_type: str | None
    fx_freshness: FreshnessLiteral
    market_value_native: Decimal | None
    market_value_base: Decimal | None
    cost_basis_base: Decimal
    unrealized_pnl_base: Decimal | None
    realized_pnl_cum_base: Decimal
    valuation_status: CompletenessLiteral
    warnings: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class PortfolioValuationResult:
    """Deterministic portfolio-level valuation summary matching ``PortfolioValuation``."""

    valuation_date: date
    base_currency: str
    total_market_value: Decimal | None
    valued_market_value: Decimal
    cash_value: Decimal
    total_invested_net: Decimal
    total_cost_basis: Decimal
    unrealized_pnl: Decimal | None
    realized_pnl_cum: Decimal
    dividends_cum: Decimal
    fees_cum: Decimal
    taxes_cum: Decimal
    completeness_status: CompletenessLiteral
    missing_price_count: int
    stale_price_count: int
    missing_fx_count: int
    stale_fx_count: int
    allocation_json: dict[str, Any]
    warnings_json: list[dict[str, Any]]
    holdings: tuple[ValuedHolding, ...]
    xirr: Decimal | None = None
    cagr: Decimal | None = None
    twr_cumulative: Decimal | None = None
    mwr_cumulative: Decimal | None = None


def classify_price_freshness(
    *,
    valuation_basis: str,
    candidate: PriceCandidate | None,
    valuation_date: date,
    as_of_ts: datetime,
    valuation_mode: ValuationMode = "daily_snapshot",
    max_lookback_days: int = 7,
    default_stale_hours: int = 48,
) -> FreshnessLiteral:
    """Classify price freshness without ever fabricating missing prices."""
    if valuation_basis == "par_value":
        return "FRESH"
    if candidate is None:
        return "MISSING"
    if candidate.is_adjusted:
        raise InvalidFinancialValueError("Adjusted prices (is_adjusted=True) are forbidden in valuation.")

    if candidate.price_type == "SPOT" or valuation_basis == "spot_24x7":
        age_hours = (as_of_ts.astimezone(timezone.utc) - candidate.price_timestamp.astimezone(timezone.utc)).total_seconds() / 3600.0
        if age_hours < 0 or age_hours > 48.0:
            return "MISSING"
        if valuation_mode == "live":
            if age_hours <= 1.0:
                return "FRESH"
            if age_hours <= 6.0:
                return "DELAYED"
            return "STALE"
        if age_hours <= 24.0:
            return "FRESH"
        if age_hours <= 36.0:
            return "DELAYED"
        return "STALE"

    cal_days = (valuation_date - candidate.price_date).days
    if cal_days < 0 or cal_days > max_lookback_days:
        return "MISSING"

    biz_days = _business_days_between(candidate.price_date, valuation_date)
    stale_biz_limit = max(2, default_stale_hours // 24)
    if biz_days <= 1:
        return "FRESH"
    if biz_days <= stale_biz_limit:
        return "DELAYED"
    return "STALE"


def classify_fx_freshness(
    *,
    candidate: FxCandidate | None,
    valuation_date: date,
    as_of_ts: datetime,
    valuation_mode: ValuationMode = "daily_snapshot",
) -> FreshnessLiteral:
    """Classify FX rate freshness independently of lookup window."""
    if candidate is None:
        return "MISSING"

    if candidate.rate_type == "SPOT":
        age_hours = (as_of_ts.astimezone(timezone.utc) - candidate.rate_timestamp.astimezone(timezone.utc)).total_seconds() / 3600.0
        if age_hours < 0 or age_hours > 48.0:
            return "MISSING"
        if valuation_mode == "live":
            if age_hours <= 1.0:
                return "FRESH"
            if age_hours <= 6.0:
                return "DELAYED"
            return "STALE"
        if age_hours <= 24.0:
            return "FRESH"
        if age_hours <= 36.0:
            return "DELAYED"
        return "STALE"

    cal_days = (valuation_date - candidate.rate_date).days
    if cal_days < 0 or cal_days > 7:
        return "MISSING"

    biz_days = _business_days_between(candidate.rate_date, valuation_date)
    if biz_days <= 1:
        return "FRESH"
    if biz_days <= 3:
        return "DELAYED"
    return "STALE"


def resolve_fx_rate(
    *,
    from_currency: str,
    to_currency: str,
    direct: FxCandidate | None,
    inverse: FxCandidate | None,
    valuation_date: date,
    as_of_ts: datetime,
    valuation_mode: ValuationMode = "daily_snapshot",
) -> ResolvedFx:
    """Resolve directional FX rate (``1 from_currency = rate_used to_currency``)."""
    if from_currency == to_currency:
        return ResolvedFx(
            from_currency=from_currency,
            to_currency=to_currency,
            rate_used=_ONE_RATE,
            rate_type="IDENTITY",
            rate_date=valuation_date,
            rate_timestamp=as_of_ts,
            provider_code=None,
            freshness="FRESH",
        )

    if direct is not None and (
        direct.base_currency != from_currency or direct.quote_currency != to_currency
    ):
        raise InvalidFinancialValueError(
            f"Direct FX candidate {direct.base_currency}/{direct.quote_currency} "
            f"does not match requested pair {from_currency}/{to_currency}."
        )
    if inverse is not None and (
        inverse.base_currency != to_currency or inverse.quote_currency != from_currency
    ):
        raise InvalidFinancialValueError(
            f"Inverse FX candidate {inverse.base_currency}/{inverse.quote_currency} "
            f"does not match requested inverse pair {to_currency}/{from_currency}."
        )

    direct_fresh = classify_fx_freshness(
        candidate=direct,
        valuation_date=valuation_date,
        as_of_ts=as_of_ts,
        valuation_mode=valuation_mode,
    )
    if direct is not None and direct_fresh != "MISSING":
        warning = (
            {
                "code": "STALE_FX_RATE",
                "pair": f"{from_currency}/{to_currency}",
                "rate_date": direct.rate_date.isoformat(),
                "rate_type": direct.rate_type,
                "provider_code": direct.provider_code,
            }
            if direct_fresh == "STALE"
            else None
        )
        return ResolvedFx(
            from_currency=from_currency,
            to_currency=to_currency,
            rate_used=quantize_rate(direct.rate),
            rate_type=direct.rate_type,
            rate_date=direct.rate_date,
            rate_timestamp=direct.rate_timestamp,
            provider_code=direct.provider_code,
            freshness=direct_fresh,
            warning=warning,
        )

    inv_fresh = classify_fx_freshness(
        candidate=inverse,
        valuation_date=valuation_date,
        as_of_ts=as_of_ts,
        valuation_mode=valuation_mode,
    )
    if inverse is not None and inv_fresh != "MISSING":
        if inverse.rate <= Decimal("0"):
            raise InvalidFinancialValueError("Inverse FX rate must be strictly positive.")
        inv_rate = quantize_rate(CALC_CONTEXT.divide(Decimal("1"), inverse.rate))
        warning = (
            {
                "code": "STALE_FX_RATE",
                "pair": f"{from_currency}/{to_currency}",
                "rate_date": inverse.rate_date.isoformat(),
                "rate_type": "INVERSE_DERIVED",
                "provider_code": inverse.provider_code,
            }
            if inv_fresh == "STALE"
            else None
        )
        return ResolvedFx(
            from_currency=from_currency,
            to_currency=to_currency,
            rate_used=inv_rate,
            rate_type="INVERSE_DERIVED",
            rate_date=inverse.rate_date,
            rate_timestamp=inverse.rate_timestamp,
            provider_code=inverse.provider_code,
            freshness=inv_fresh,
            warning=warning,
        )

    return ResolvedFx(
        from_currency=from_currency,
        to_currency=to_currency,
        rate_used=None,
        rate_type=None,
        rate_date=None,
        rate_timestamp=None,
        provider_code=None,
        freshness="MISSING",
        warning={
            "code": "MISSING_FX_RATE",
            "pair": f"{from_currency}/{to_currency}",
            "valuation_date": valuation_date.isoformat(),
            "lookback_days": 7,
        },
    )


def value_holding(
    *,
    holding: HoldingInput,
    base_currency: str,
    price_candidate: PriceCandidate | None,
    direct_fx: FxCandidate | None,
    inverse_fx: FxCandidate | None,
    valuation_date: date,
    as_of_ts: datetime,
    valuation_mode: ValuationMode = "daily_snapshot",
) -> ValuedHolding:
    """Compute deterministic valuation and attribution for a single open holding."""
    qty = quantize_qty(holding.quantity)
    cost_base = quantize_fiat(holding.cost_basis_base)
    realized_base = quantize_fiat(holding.realized_pnl_cum_base)
    warnings: list[dict[str, Any]] = []

    if price_candidate is not None:
        if price_candidate.instrument_id != holding.instrument_id:
            raise InvalidFinancialValueError(
                f"Price candidate instrument_id {price_candidate.instrument_id} "
                f"does not match holding instrument_id {holding.instrument_id}."
            )
        if price_candidate.currency != holding.native_currency:
            raise InvalidFinancialValueError(
                f"Price candidate currency {price_candidate.currency} "
                f"does not match holding currency {holding.native_currency}."
            )

    price_fresh = classify_price_freshness(
        valuation_basis=holding.valuation_basis,
        candidate=price_candidate,
        valuation_date=valuation_date,
        as_of_ts=as_of_ts,
        valuation_mode=valuation_mode,
        max_lookback_days=holding.max_lookback_days,
        default_stale_hours=holding.default_stale_hours,
    )

    if holding.valuation_basis == "par_value":
        px_native: Decimal | None = _ONE_PRICE
        px_source: str | None = "par_value"
        px_type: str | None = "MANUAL"
        px_date: date | None = valuation_date
        px_ts: datetime | None = as_of_ts
    elif price_fresh == "MISSING" or price_candidate is None:
        px_native = None
        px_source = None
        px_type = None
        px_date = None
        px_ts = None
        warnings.append(
            {
                "code": "MISSING_PRICE",
                "instrument_id": str(holding.instrument_id),
                "symbol": holding.symbol,
                "valuation_date": valuation_date.isoformat(),
            }
        )
    else:
        px_native = quantize_price(price_candidate.close_price)
        px_source = price_candidate.provider_code
        px_type = price_candidate.price_type
        px_date = price_candidate.price_date
        px_ts = price_candidate.price_timestamp
        if price_fresh == "STALE":
            warnings.append(
                {
                    "code": "STALE_PRICE",
                    "instrument_id": str(holding.instrument_id),
                    "symbol": holding.symbol,
                    "price_date": price_candidate.price_date.isoformat(),
                    "provider_code": price_candidate.provider_code,
                }
            )

    fx = resolve_fx_rate(
        from_currency=holding.native_currency,
        to_currency=base_currency,
        direct=direct_fx,
        inverse=inverse_fx,
        valuation_date=valuation_date,
        as_of_ts=as_of_ts,
        valuation_mode=valuation_mode,
    )
    if fx.warning is not None:
        warnings.append(fx.warning)

    mv_native = (
        round_half_even_6(CALC_CONTEXT.multiply(qty, px_native))
        if px_native is not None
        else None
    )
    mv_base = (
        round_half_even_6(CALC_CONTEXT.multiply(mv_native, fx.rate_used))
        if (mv_native is not None and fx.rate_used is not None)
        else None
    )
    unrealized_base = quantize_fiat(mv_base - cost_base) if mv_base is not None else None

    if price_fresh == "MISSING" or fx.freshness == "MISSING":
        status: CompletenessLiteral = "INCOMPLETE"
    elif price_fresh == "STALE" or fx.freshness == "STALE":
        status = "ESTIMATED"
    else:
        status = "COMPLETE"

    return ValuedHolding(
        account_id=holding.account_id,
        instrument_id=holding.instrument_id,
        symbol=holding.symbol,
        asset_group=holding.asset_group,
        quantity=qty,
        native_currency=holding.native_currency,
        base_currency=base_currency,
        market_price_native=px_native,
        price_source=px_source,
        price_type=px_type,
        price_date=px_date,
        price_timestamp=px_ts,
        is_adjusted=False,
        price_freshness=price_fresh,
        fx_rate_used=fx.rate_used,
        fx_rate_type=fx.rate_type,
        fx_freshness=fx.freshness,
        market_value_native=mv_native,
        market_value_base=mv_base,
        cost_basis_base=cost_base,
        unrealized_pnl_base=unrealized_base,
        realized_pnl_cum_base=realized_base,
        valuation_status=status,
        warnings=tuple(warnings),
    )


def aggregate_portfolio_valuation(
    *,
    valuation_date: date,
    base_currency: str,
    valued_holdings: tuple[ValuedHolding, ...],
    closed_realized_pnl_base: Decimal,
    cash_balances: dict[str, Decimal],
    cash_fx_by_currency: dict[str, ResolvedFx],
    total_invested_net: Decimal,
    dividends_cum: Decimal,
    fees_cum: Decimal,
    taxes_cum: Decimal,
) -> PortfolioValuationResult:
    """Aggregate valued open holdings, closed realized P&L, and cash into ``PortfolioValuationResult``."""
    valued_mv = _ZERO_FIAT
    open_cost = _ZERO_FIAT
    realized_cum = quantize_fiat(closed_realized_pnl_base)
    missing_price_count = 0
    stale_price_count = 0
    missing_fx_count = 0
    stale_fx_count = 0
    warnings: list[dict[str, Any]] = []
    by_asset_group: dict[str, Decimal] = {}
    by_currency: dict[str, Decimal] = {}

    for h in valued_holdings:
        realized_cum = quantize_fiat(realized_cum + h.realized_pnl_cum_base)
        open_cost = quantize_fiat(open_cost + h.cost_basis_base)
        if h.price_freshness == "MISSING":
            missing_price_count += 1
        elif h.price_freshness == "STALE":
            stale_price_count += 1
        if h.fx_freshness == "MISSING":
            missing_fx_count += 1
        elif h.fx_freshness == "STALE":
            stale_fx_count += 1
        if h.market_value_base is not None:
            valued_mv = quantize_fiat(valued_mv + h.market_value_base)
            by_asset_group[h.asset_group] = quantize_fiat(
                by_asset_group.get(h.asset_group, _ZERO_FIAT) + h.market_value_base
            )
            by_currency[h.native_currency] = quantize_fiat(
                by_currency.get(h.native_currency, _ZERO_FIAT) + h.market_value_base
            )
        warnings.extend(h.warnings)

    cash_total = _ZERO_FIAT
    for ccy, amt in sorted(cash_balances.items()):
        amt_q = quantize_fiat(amt)
        if amt_q == _ZERO_FIAT:
            continue
        fx = cash_fx_by_currency.get(ccy)
        if fx is None or fx.freshness == "MISSING" or fx.rate_used is None:
            missing_fx_count += 1
            warnings.append(
                fx.warning
                if (fx is not None and fx.warning is not None)
                else {
                    "code": "MISSING_FX_RATE",
                    "pair": f"{ccy}/{base_currency}",
                    "valuation_date": valuation_date.isoformat(),
                    "lookback_days": 7,
                }
            )
            continue
        if fx.freshness == "STALE":
            stale_fx_count += 1
            if fx.warning is not None:
                warnings.append(fx.warning)
        cash_base = round_half_even_6(CALC_CONTEXT.multiply(amt_q, fx.rate_used))
        cash_total = quantize_fiat(cash_total + cash_base)
        by_asset_group["cash"] = quantize_fiat(by_asset_group.get("cash", _ZERO_FIAT) + cash_base)
        by_currency[ccy] = quantize_fiat(by_currency.get(ccy, _ZERO_FIAT) + cash_base)

    if missing_price_count > 0 or missing_fx_count > 0:
        completeness: CompletenessLiteral = "INCOMPLETE"
        total_mv: Decimal | None = None
        unrealized: Decimal | None = None
    elif stale_price_count > 0 or stale_fx_count > 0:
        completeness = "ESTIMATED"
        total_mv = quantize_fiat(valued_mv + cash_total)
        unrealized = quantize_fiat(valued_mv - open_cost)
    else:
        completeness = "COMPLETE"
        total_mv = quantize_fiat(valued_mv + cash_total)
        unrealized = quantize_fiat(valued_mv - open_cost)

    allocation_json = {
        "by_asset_group": {k: str(v) for k, v in sorted(by_asset_group.items())},
        "by_currency": {k: str(v) for k, v in sorted(by_currency.items())},
    }
    return PortfolioValuationResult(
        valuation_date=valuation_date,
        base_currency=base_currency,
        total_market_value=total_mv,
        valued_market_value=valued_mv,
        cash_value=cash_total,
        total_invested_net=quantize_fiat(total_invested_net),
        total_cost_basis=open_cost,
        unrealized_pnl=unrealized,
        realized_pnl_cum=realized_cum,
        dividends_cum=quantize_fiat(dividends_cum),
        fees_cum=quantize_fiat(fees_cum),
        taxes_cum=quantize_fiat(taxes_cum),
        completeness_status=completeness,
        missing_price_count=missing_price_count,
        stale_price_count=stale_price_count,
        missing_fx_count=missing_fx_count,
        stale_fx_count=stale_fx_count,
        allocation_json=allocation_json,
        warnings_json=warnings,
        holdings=valued_holdings,
    )
