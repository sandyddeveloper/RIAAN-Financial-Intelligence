"""Stage 3 Portfolio Valuation Service: locked historical reconstruction and persistence."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.accounting.decimal_ctx import quantize_fiat
from app.accounting.errors import MissingPositionSnapshotError
from app.accounting.repositories.containers import PortfolioRepository
from app.accounting.services.return_metrics import ValuationPoint, compute_return_metrics
from app.accounting.services.valuation_calc import (
    FxCandidate,
    HoldingInput,
    PortfolioValuationResult,
    PriceCandidate,
    ResolvedFx,
    ValuationMode,
    aggregate_portfolio_valuation,
    resolve_fx_rate,
    value_holding,
)
from app.core.exceptions import NotFoundError
from app.db.models.accounting import (
    AssetCategory,
    CurrencyExchangeRate,
    FinancialInstrument,
    PortfolioValuation,
    PositionSnapshot,
    PriceHistory,
    Transaction,
    TransactionEntry,
)
from app.db.models.connections import DataProvider

_ZERO_FIAT = Decimal("0.000000")
_ZERO_QTY = Decimal("0.000000000000")

_PROVIDER_PRIORITY: dict[str, int] = {
    "nse_bhavcopy": 100,
    "amfi_nav": 100,
    "rbi_dbie": 100,
    "fred": 95,
    "ccxt_public": 90,
    "mfapi": 80,
    "yfinance": 70,
    "manual": 10,
}

_MAX_LOOKBACK_BY_GROUP: dict[str, int] = {
    "equity": 7,
    "etf": 7,
    "mutual_fund": 10,
    "crypto": 2,
    "cash": 7,
}


_PRICE_TYPE_RANK: dict[str, int] = {
    "EOD_CLOSE": 4,
    "NAV": 4,
    "SPOT": 3,
    "DELAYED": 2,
    "MANUAL": 1,
}


def _provider_rank(code: str) -> int:
    return _PROVIDER_PRIORITY.get(code, 50)


def _price_type_rank(price_type: str) -> int:
    return _PRICE_TYPE_RANK.get(price_type, 0)


class PortfolioValuationService:
    """Computes and persists deterministic ``PortfolioValuation`` snapshots under portfolio lock."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._portfolio_repo = PortfolioRepository(db)

    async def compute_valuation(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        valuation_date: date,
        as_of_ts: datetime | None = None,
        valuation_mode: ValuationMode = "daily_snapshot",
    ) -> PortfolioValuationResult:
        """Compute and idempotently persist ``PortfolioValuation`` for ``(portfolio_id, valuation_date)``."""
        eff_ts = (
            as_of_ts.astimezone(timezone.utc)
            if as_of_ts is not None
            else datetime(
                valuation_date.year,
                valuation_date.month,
                valuation_date.day,
                23,
                59,
                59,
                tzinfo=timezone.utc,
            )
        )
        result = await self._compute_locked(
            user_id=user_id,
            portfolio_id=portfolio_id,
            valuation_date=valuation_date,
            as_of_ts=eff_ts,
            valuation_mode=valuation_mode,
        )
        await self._upsert_valuation(
            user_id=user_id,
            portfolio_id=portfolio_id,
            result=result,
            computed_at=eff_ts,
        )
        return result

    async def preview_holdings_valuation(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        valuation_date: date,
        as_of_ts: datetime | None = None,
        valuation_mode: ValuationMode = "live",
    ) -> PortfolioValuationResult:
        """Compute deterministic valuation & per-holding attribution without persisting."""
        eff_ts = (
            as_of_ts.astimezone(timezone.utc)
            if as_of_ts is not None
            else datetime.now(timezone.utc)
        )
        return await self._compute_locked(
            user_id=user_id,
            portfolio_id=portfolio_id,
            valuation_date=valuation_date,
            as_of_ts=eff_ts,
            valuation_mode=valuation_mode,
        )

    async def _compute_locked(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        valuation_date: date,
        as_of_ts: datetime,
        valuation_mode: ValuationMode,
    ) -> PortfolioValuationResult:
        portfolio = await self._portfolio_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")

        # Reuse the exact accounting portfolio advisory lock within this transaction.
        await self._portfolio_repo.acquire_portfolio_lock(portfolio_id=portfolio.id)

        # 1. Select latest PositionSnapshot per (account_id, instrument_id) on or before valuation_date.
        snap_stmt = (
            select(PositionSnapshot, FinancialInstrument, AssetCategory)
            .join(FinancialInstrument, PositionSnapshot.instrument_id == FinancialInstrument.id)
            .join(AssetCategory, FinancialInstrument.category_id == AssetCategory.id)
            .where(
                PositionSnapshot.user_id == user_id,
                PositionSnapshot.portfolio_id == portfolio.id,
                PositionSnapshot.as_of_date <= valuation_date,
            )
            .order_by(
                PositionSnapshot.account_id.asc(),
                PositionSnapshot.instrument_id.asc(),
                PositionSnapshot.as_of_date.desc(),
            )
        )
        seen_keys: set[tuple[UUID, UUID]] = set()
        open_inputs: list[HoldingInput] = []
        closed_realized_pnl = _ZERO_FIAT

        for snap, inst, cat in (await self._db.execute(snap_stmt)).all():
            key = (snap.account_id, snap.instrument_id)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            if snap.quantity > _ZERO_QTY:
                open_inputs.append(
                    HoldingInput(
                        account_id=snap.account_id,
                        instrument_id=snap.instrument_id,
                        symbol=inst.canonical_symbol,
                        asset_group=cat.asset_group,
                        valuation_basis=inst.valuation_basis,
                        native_currency=inst.currency,
                        quantity=snap.quantity,
                        cost_basis_native=snap.cost_basis_native,
                        cost_basis_base=snap.cost_basis_base,
                        realized_pnl_cum_base=snap.realized_pnl_cum_base,
                        default_stale_hours=cat.default_stale_hours,
                        max_lookback_days=_MAX_LOOKBACK_BY_GROUP.get(cat.asset_group, 7),
                    )
                )
            else:
                closed_realized_pnl = quantize_fiat(
                    closed_realized_pnl + snap.realized_pnl_cum_base
                )

        # 2. Missing-snapshot guard: every (account_id, instrument_id) with active posted ASSET_POSITION
        #    entries on trade_date <= valuation_date MUST have a snapshot <= valuation_date.
        rev_pos_txn = aliased(Transaction)
        active_pos_keys_stmt = (
            select(Transaction.account_id, TransactionEntry.instrument_id)
            .join(Transaction, TransactionEntry.transaction_id == Transaction.id)
            .outerjoin(
                rev_pos_txn,
                and_(
                    rev_pos_txn.reverses_txn_id == Transaction.id,
                    rev_pos_txn.is_reversal.is_(True),
                    rev_pos_txn.status == "posted",
                ),
            )
            .where(
                Transaction.user_id == user_id,
                Transaction.portfolio_id == portfolio.id,
                Transaction.trade_date <= valuation_date,
                Transaction.is_reversal.is_(False),
                Transaction.status == "posted",
                rev_pos_txn.id.is_(None),
                TransactionEntry.entry_account_type == "ASSET_POSITION",
                TransactionEntry.instrument_id.is_not(None),
            )
            .distinct()
        )
        for acc_id, inst_id in (await self._db.execute(active_pos_keys_stmt)).all():
            if inst_id is not None and (acc_id, inst_id) not in seen_keys:
                raise MissingPositionSnapshotError(
                    f"Missing historical position snapshot for account={acc_id} instrument={inst_id} "
                    f"on or before {valuation_date}."
                )

        # 3. Historical per-currency cash reconstruction up to valuation_date.
        cash_hist_stmt = (
            select(
                TransactionEntry.currency,
                func.coalesce(
                    func.sum(
                        case(
                            (TransactionEntry.direction == "DEBIT", TransactionEntry.amount),
                            else_=-TransactionEntry.amount,
                        )
                    ),
                    _ZERO_FIAT,
                ).label("net_cash"),
            )
            .join(Transaction, TransactionEntry.transaction_id == Transaction.id)
            .where(
                Transaction.user_id == user_id,
                Transaction.portfolio_id == portfolio.id,
                Transaction.trade_date <= valuation_date,
                Transaction.status == "posted",
                TransactionEntry.entry_account_type == "CASH",
            )
            .group_by(TransactionEntry.currency)
        )
        cash_balances: dict[str, Decimal] = {}
        for ccy, amt_raw in (await self._db.execute(cash_hist_stmt)).all():
            amt_q = quantize_fiat(amt_raw)
            if amt_q != _ZERO_FIAT:
                cash_balances[ccy] = amt_q

        # 4. Reversal-aware cumulative ledger totals up to valuation_date.
        rev_txn = aliased(Transaction)
        active_txn_stmt = (
            select(Transaction)
            .outerjoin(
                rev_txn,
                and_(
                    rev_txn.reverses_txn_id == Transaction.id,
                    rev_txn.is_reversal.is_(True),
                    rev_txn.status == "posted",
                ),
            )
            .where(
                Transaction.user_id == user_id,
                Transaction.portfolio_id == portfolio.id,
                Transaction.trade_date <= valuation_date,
                Transaction.is_reversal.is_(False),
                Transaction.status == "posted",
                rev_txn.id.is_(None),
            )
        )
        active_txns = list((await self._db.execute(active_txn_stmt)).scalars().all())
        fees_cum = quantize_fiat(sum((t.total_fees_base for t in active_txns), _ZERO_FIAT))
        taxes_cum = quantize_fiat(sum((t.total_taxes_base for t in active_txns), _ZERO_FIAT))

        rev_div_txn = aliased(Transaction)
        div_stmt = (
            select(TransactionEntry.base_amount)
            .join(Transaction, TransactionEntry.transaction_id == Transaction.id)
            .outerjoin(
                rev_div_txn,
                and_(
                    rev_div_txn.reverses_txn_id == Transaction.id,
                    rev_div_txn.is_reversal.is_(True),
                    rev_div_txn.status == "posted",
                ),
            )
            .where(
                Transaction.user_id == user_id,
                Transaction.portfolio_id == portfolio.id,
                Transaction.trade_date <= valuation_date,
                Transaction.is_reversal.is_(False),
                Transaction.status == "posted",
                rev_div_txn.id.is_(None),
                TransactionEntry.entry_account_type == "INCOME_DIVIDEND",
                TransactionEntry.direction == "CREDIT",
            )
        )
        dividends_cum = quantize_fiat(
            sum((await self._db.execute(div_stmt)).scalars().all(), _ZERO_FIAT)
        )

        # Net external cash flows (DEPOSIT/TRANSFER_IN positive into invested capital, WITHDRAWAL negative).
        rev_ext_txn = aliased(Transaction)
        ext_cf_stmt = (
            select(
                Transaction.trade_date,
                TransactionEntry.direction,
                TransactionEntry.base_amount,
            )
            .join(Transaction, TransactionEntry.transaction_id == Transaction.id)
            .outerjoin(
                rev_ext_txn,
                and_(
                    rev_ext_txn.reverses_txn_id == Transaction.id,
                    rev_ext_txn.is_reversal.is_(True),
                    rev_ext_txn.status == "posted",
                ),
            )
            .where(
                Transaction.user_id == user_id,
                Transaction.portfolio_id == portfolio.id,
                Transaction.trade_date <= valuation_date,
                Transaction.is_reversal.is_(False),
                Transaction.is_external_cash_flow.is_(True),
                Transaction.status == "posted",
                rev_ext_txn.id.is_(None),
                TransactionEntry.entry_account_type == "EXTERNAL_CAPITAL",
            )
        )
        daily_portfolio_flows: dict[date, Decimal] = {}
        total_invested_net = _ZERO_FIAT
        for flow_date, direction, base_amt in (await self._db.execute(ext_cf_stmt)).all():
            signed_amt = base_amt if direction == "CREDIT" else -base_amt
            daily_portfolio_flows[flow_date] = quantize_fiat(
                daily_portfolio_flows.get(flow_date, _ZERO_FIAT) + signed_amt
            )
            total_invested_net = quantize_fiat(total_invested_net + signed_amt)

        # 5. Value each open holding using unadjusted prices & bounded FX resolution.
        fx_cache: dict[str, tuple[FxCandidate | None, FxCandidate | None]] = {}
        valued_holdings = []
        for h in open_inputs:
            px_cand = (
                None
                if h.valuation_basis == "par_value"
                else await self._find_best_price(
                    instrument_id=h.instrument_id,
                    valuation_date=valuation_date,
                    as_of_ts=as_of_ts,
                    max_lookback_days=h.max_lookback_days,
                )
            )
            if h.native_currency not in fx_cache:
                fx_cache[h.native_currency] = await self._find_fx_pair_candidates(
                    from_currency=h.native_currency,
                    to_currency=portfolio.base_currency,
                    valuation_date=valuation_date,
                    as_of_ts=as_of_ts,
                )
            direct_fx, inverse_fx = fx_cache[h.native_currency]
            valued_holdings.append(
                value_holding(
                    holding=h,
                    base_currency=portfolio.base_currency,
                    price_candidate=px_cand,
                    direct_fx=direct_fx,
                    inverse_fx=inverse_fx,
                    valuation_date=valuation_date,
                    as_of_ts=as_of_ts,
                    valuation_mode=valuation_mode,
                )
            )

        cash_fx_by_currency: dict[str, ResolvedFx] = {}
        for ccy in cash_balances:
            if ccy not in fx_cache:
                fx_cache[ccy] = await self._find_fx_pair_candidates(
                    from_currency=ccy,
                    to_currency=portfolio.base_currency,
                    valuation_date=valuation_date,
                    as_of_ts=as_of_ts,
                )
            direct_fx, inverse_fx = fx_cache[ccy]
            cash_fx_by_currency[ccy] = resolve_fx_rate(
                from_currency=ccy,
                to_currency=portfolio.base_currency,
                direct=direct_fx,
                inverse=inverse_fx,
                valuation_date=valuation_date,
                as_of_ts=as_of_ts,
                valuation_mode=valuation_mode,
            )

        base_result = aggregate_portfolio_valuation(
            valuation_date=valuation_date,
            base_currency=portfolio.base_currency,
            valued_holdings=tuple(valued_holdings),
            closed_realized_pnl_base=closed_realized_pnl,
            cash_balances=cash_balances,
            cash_fx_by_currency=cash_fx_by_currency,
            total_invested_net=total_invested_net,
            dividends_cum=dividends_cum,
            fees_cum=fees_cum,
            taxes_cum=taxes_cum,
        )

        hist_flow_dates = [
            d
            for d, amt in daily_portfolio_flows.items()
            if d < valuation_date and amt != _ZERO_FIAT
        ]
        historical_valuations: dict[date, ValuationPoint] = {}
        if hist_flow_dates:
            hist_stmt = select(PortfolioValuation).where(
                PortfolioValuation.user_id == user_id,
                PortfolioValuation.portfolio_id == portfolio.id,
                PortfolioValuation.valuation_date.in_(hist_flow_dates),
            )
            for hv in (await self._db.execute(hist_stmt)).scalars().all():
                historical_valuations[hv.valuation_date] = ValuationPoint(
                    valuation_date=hv.valuation_date,
                    total_market_value=hv.total_market_value,
                    completeness_status=hv.completeness_status,
                )

        ret = compute_return_metrics(
            daily_portfolio_flows=daily_portfolio_flows,
            historical_valuations=historical_valuations,
            valuation_date=valuation_date,
            total_market_value=base_result.total_market_value,
            completeness_status=base_result.completeness_status,
        )
        return replace(
            base_result,
            xirr=ret.xirr,
            cagr=ret.cagr,
            twr_cumulative=ret.twr_cumulative,
            mwr_cumulative=ret.mwr_cumulative,
            warnings_json=[*base_result.warnings_json, *ret.warnings],
        )

    async def _find_best_price(
        self,
        *,
        instrument_id: UUID,
        valuation_date: date,
        as_of_ts: datetime,
        max_lookback_days: int,
    ) -> PriceCandidate | None:
        min_date = valuation_date - timedelta(days=max_lookback_days)
        stmt = (
            select(PriceHistory, DataProvider.code)
            .join(DataProvider, PriceHistory.provider_id == DataProvider.id)
            .where(
                PriceHistory.instrument_id == instrument_id,
                PriceHistory.is_adjusted.is_(False),
                PriceHistory.price_date <= valuation_date,
                PriceHistory.price_date >= min_date,
                PriceHistory.price_timestamp <= as_of_ts,
            )
            .order_by(
                PriceHistory.price_date.desc(),
                PriceHistory.price_timestamp.desc(),
                PriceHistory.id.desc(),
            )
            .limit(20)
        )
        rows = (await self._db.execute(stmt)).all()
        if not rows:
            return None
        best_px, best_code = max(
            rows,
            key=lambda item: (
                item[0].price_date,
                _provider_rank(item[1]),
                _price_type_rank(item[0].price_type),
                item[0].price_timestamp,
                item[0].id,
            ),
        )
        return PriceCandidate(
            instrument_id=best_px.instrument_id,
            provider_code=best_code,
            price_date=best_px.price_date,
            price_timestamp=best_px.price_timestamp,
            price_type=best_px.price_type,
            close_price=best_px.close_price,
            currency=best_px.currency,
            is_adjusted=best_px.is_adjusted,
        )

    async def _find_fx_pair_candidates(
        self,
        *,
        from_currency: str,
        to_currency: str,
        valuation_date: date,
        as_of_ts: datetime,
    ) -> tuple[FxCandidate | None, FxCandidate | None]:
        if from_currency == to_currency:
            return None, None
        direct = await self._find_best_fx_row(
            base_currency=from_currency,
            quote_currency=to_currency,
            valuation_date=valuation_date,
            as_of_ts=as_of_ts,
        )
        inverse = await self._find_best_fx_row(
            base_currency=to_currency,
            quote_currency=from_currency,
            valuation_date=valuation_date,
            as_of_ts=as_of_ts,
        )
        return direct, inverse

    async def _find_best_fx_row(
        self,
        *,
        base_currency: str,
        quote_currency: str,
        valuation_date: date,
        as_of_ts: datetime,
    ) -> FxCandidate | None:
        min_date = valuation_date - timedelta(days=7)
        stmt = (
            select(CurrencyExchangeRate, DataProvider.code)
            .join(DataProvider, CurrencyExchangeRate.provider_id == DataProvider.id)
            .where(
                CurrencyExchangeRate.base_currency == base_currency,
                CurrencyExchangeRate.quote_currency == quote_currency,
                CurrencyExchangeRate.rate_date <= valuation_date,
                CurrencyExchangeRate.rate_date >= min_date,
                CurrencyExchangeRate.rate_timestamp <= as_of_ts,
            )
            .order_by(
                CurrencyExchangeRate.rate_date.desc(),
                CurrencyExchangeRate.rate_timestamp.desc(),
                CurrencyExchangeRate.id.desc(),
            )
            .limit(20)
        )
        rows = (await self._db.execute(stmt)).all()
        if not rows:
            return None
        best_fx, best_code = max(
            rows,
            key=lambda item: (
                item[0].rate_date,
                _provider_rank(item[1]),
                item[0].rate_timestamp,
                item[0].id,
            ),
        )
        return FxCandidate(
            base_currency=best_fx.base_currency,
            quote_currency=best_fx.quote_currency,
            rate=best_fx.rate,
            rate_date=best_fx.rate_date,
            rate_timestamp=best_fx.rate_timestamp,
            rate_type=best_fx.rate_type,
            provider_code=best_code,
        )

    async def _upsert_valuation(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        result: PortfolioValuationResult,
        computed_at: datetime,
    ) -> PortfolioValuation:
        stmt = select(PortfolioValuation).where(
            PortfolioValuation.user_id == user_id,
            PortfolioValuation.portfolio_id == portfolio_id,
            PortfolioValuation.valuation_date == result.valuation_date,
        )
        row = (await self._db.execute(stmt)).scalar_one_or_none()
        if row is None:
            row = PortfolioValuation(
                user_id=user_id,
                portfolio_id=portfolio_id,
                valuation_date=result.valuation_date,
                base_currency=result.base_currency,
                total_market_value=result.total_market_value,
                valued_market_value=result.valued_market_value,
                cash_value=result.cash_value,
                total_invested_net=result.total_invested_net,
                total_cost_basis=result.total_cost_basis,
                unrealized_pnl=result.unrealized_pnl,
                realized_pnl_cum=result.realized_pnl_cum,
                dividends_cum=result.dividends_cum,
                fees_cum=result.fees_cum,
                taxes_cum=result.taxes_cum,
                xirr=result.xirr,
                cagr=result.cagr,
                twr_cumulative=result.twr_cumulative,
                mwr_cumulative=result.mwr_cumulative,
                completeness_status=result.completeness_status,
                missing_price_count=result.missing_price_count,
                stale_price_count=result.stale_price_count,
                missing_fx_count=result.missing_fx_count,
                stale_fx_count=result.stale_fx_count,
                allocation_json=result.allocation_json,
                warnings_json=result.warnings_json,
                computed_at=computed_at,
            )
            self._db.add(row)
        else:
            row.base_currency = result.base_currency
            row.total_market_value = result.total_market_value
            row.valued_market_value = result.valued_market_value
            row.cash_value = result.cash_value
            row.total_invested_net = result.total_invested_net
            row.total_cost_basis = result.total_cost_basis
            row.unrealized_pnl = result.unrealized_pnl
            row.realized_pnl_cum = result.realized_pnl_cum
            row.dividends_cum = result.dividends_cum
            row.fees_cum = result.fees_cum
            row.taxes_cum = result.taxes_cum
            row.xirr = result.xirr
            row.cagr = result.cagr
            row.twr_cumulative = result.twr_cumulative
            row.mwr_cumulative = result.mwr_cumulative
            row.completeness_status = result.completeness_status
            row.missing_price_count = result.missing_price_count
            row.stale_price_count = result.stale_price_count
            row.missing_fx_count = result.missing_fx_count
            row.stale_fx_count = result.stale_fx_count
            row.allocation_json = result.allocation_json
            row.warnings_json = result.warnings_json
            row.computed_at = computed_at
        await self._db.flush()
        return row
