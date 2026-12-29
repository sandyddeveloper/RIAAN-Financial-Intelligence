"""PostgreSQL 18 integration tests for Stage 3 Portfolio Valuation Service."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from app.accounting.errors import MissingPositionSnapshotError
from app.accounting.schemas.market_data import IngestFxRateRequest, IngestPriceRequest
from app.accounting.services.commands import (
    FeeInput,
    JournalLegInput,
    PostTransactionCommand,
    ReverseTransactionCommand,
)
from app.accounting.services.market_data_service import MarketDataService
from app.accounting.services.posting_service import PostingService
from app.accounting.services.reversal_service import ReversalService
from app.accounting.services.valuation_service import PortfolioValuationService
from app.core.exceptions import NotFoundError
from app.db.models.accounting import (
    Account,
    AssetCategory,
    FinancialInstrument,
    Portfolio,
    PortfolioValuation,
)
from app.db.models.connections import DataProvider
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.integration.test_accounting_api import _seed_owner_and_viewer

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_portfolio_valuation_service_end_to_end_pg(db_engine: AsyncEngine) -> None:
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    owner_hdr, _viewer_hdr, inst_inr_id = await _seed_owner_and_viewer(db_engine)
    assert owner_hdr

    async with factory() as s:
        async with s.begin():
            p = Portfolio(
                user_id=(await s.execute(select(Portfolio.user_id).limit(1))).scalar_one_or_none()
                or (await s.execute(text("SELECT id FROM users WHERE role = 'owner' LIMIT 1"))).scalar_one(),
                name="Val Stage3 Portfolio",
                base_currency="INR",
                is_default=True,
            )
            s.add(p)
            await s.flush()
            owner_id = p.user_id
            p_id = p.id

            a1 = Account(
                user_id=owner_id,
                portfolio_id=p_id,
                account_type="demat_equity",
                institution_name="Zerodha",
                label="Demat 1",
                base_currency="INR",
            )
            a2 = Account(
                user_id=owner_id,
                portfolio_id=p_id,
                account_type="demat_equity",
                institution_name="Groww",
                label="Demat 2",
                base_currency="INR",
            )
            s.add_all([a1, a2])

            eq_cat = (
                await s.execute(select(AssetCategory).where(AssetCategory.code == "IN_EQUITY"))
            ).scalar_one()
            inst_usd = FinancialInstrument(
                category_id=eq_cat.id,
                canonical_symbol="VAL_AAPL",
                name="Apple Val Test",
                exchange_code="NASDAQ",
                currency="USD",
                quantity_scale=0,
                allows_fractional=False,
                valuation_basis="market_close",
                allows_short=False,
            )
            inst_closed = FinancialInstrument(
                category_id=eq_cat.id,
                canonical_symbol="VAL_CLOSED",
                name="Closed Val Test",
                exchange_code="NSE",
                currency="INR",
                quantity_scale=0,
                allows_fractional=False,
                valuation_basis="market_close",
                allows_short=False,
            )
            s.add_all([inst_usd, inst_closed])

            prov = (
                await s.execute(select(DataProvider).where(DataProvider.code == "nse_bhavcopy"))
            ).scalar_one_or_none()
            if prov is None:
                prov = DataProvider(
                    id=uuid4(),
                    code="nse_bhavcopy",
                    name="NSE Bhavcopy",
                    category="free",
                    is_enabled=True,
                )
                s.add(prov)
            await s.flush()
            a1_id, a2_id = a1.id, a2.id
            inst_usd_id, inst_closed_id = inst_usd.id, inst_closed.id

    # Seed deposits, multi-account holdings of inst_inr, closed position with realized gain, and USD holding.
    async with factory() as s:
        async with s.begin():
            post = PostingService(s)
            await post.post_transaction(
                PostTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    account_id=a1_id,
                    txn_type="DEPOSIT",
                    trade_date=date(2026, 12, 1),
                    settlement_date=date(2026, 12, 1),
                    settlement_status="CONFIRMED",
                    effective_at=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
                    currency="INR",
                    gross_amount=Decimal("200000"),
                    net_amount=Decimal("200000"),
                    is_external_cash_flow=True,
                    source_type="manual",
                    idempotency_key="val-dep-1",
                    legs=(
                        JournalLegInput("CASH", "DEBIT", Decimal("200000"), "INR"),
                        JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("200000"), "INR"),
                    ),
                )
            )
            # Buy 10 inst_inr in a1 and 5 inst_inr in a2 (multi-account aggregation = 15 shares).
            await post.post_transaction(
                PostTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    account_id=a1_id,
                    txn_type="BUY",
                    trade_date=date(2026, 12, 2),
                    settlement_date=date(2026, 12, 2),
                    settlement_status="CONFIRMED",
                    effective_at=datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc),
                    currency="INR",
                    gross_amount=Decimal("10000"),
                    net_amount=Decimal("10000"),
                    source_type="manual",
                    idempotency_key="val-buy-inr-a1",
                    legs=(
                        JournalLegInput(
                            "ASSET_POSITION", "DEBIT", Decimal("10000"), "INR",
                            instrument_id=inst_inr_id, quantity=Decimal("10"), unit_price=Decimal("1000"),
                        ),
                        JournalLegInput("CASH", "CREDIT", Decimal("10000"), "INR"),
                    ),
                )
            )
            await post.post_transaction(
                PostTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    account_id=a2_id,
                    txn_type="BUY",
                    trade_date=date(2026, 12, 3),
                    settlement_date=date(2026, 12, 3),
                    settlement_status="CONFIRMED",
                    effective_at=datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc),
                    currency="INR",
                    gross_amount=Decimal("6000"),
                    net_amount=Decimal("6000"),
                    source_type="manual",
                    idempotency_key="val-buy-inr-a2",
                    legs=(
                        JournalLegInput(
                            "ASSET_POSITION", "DEBIT", Decimal("6000"), "INR",
                            instrument_id=inst_inr_id, quantity=Decimal("5"), unit_price=Decimal("1200"),
                        ),
                        JournalLegInput("CASH", "CREDIT", Decimal("6000"), "INR"),
                    ),
                )
            )
            # Buy & fully sell inst_closed for +2,500 INR realized profit.
            await post.post_transaction(
                PostTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    account_id=a1_id,
                    txn_type="BUY",
                    trade_date=date(2026, 12, 4),
                    settlement_date=date(2026, 12, 4),
                    settlement_status="CONFIRMED",
                    effective_at=datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc),
                    currency="INR",
                    gross_amount=Decimal("5000"),
                    net_amount=Decimal("5000"),
                    source_type="manual",
                    idempotency_key="val-buy-closed",
                    legs=(
                        JournalLegInput(
                            "ASSET_POSITION", "DEBIT", Decimal("5000"), "INR",
                            instrument_id=inst_closed_id, quantity=Decimal("5"), unit_price=Decimal("1000"),
                        ),
                        JournalLegInput("CASH", "CREDIT", Decimal("5000"), "INR"),
                    ),
                )
            )
            await post.post_transaction(
                PostTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    account_id=a1_id,
                    txn_type="SELL",
                    trade_date=date(2026, 12, 5),
                    settlement_date=date(2026, 12, 5),
                    settlement_status="CONFIRMED",
                    effective_at=datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc),
                    currency="INR",
                    gross_amount=Decimal("7500"),
                    net_amount=Decimal("7500"),
                    source_type="manual",
                    idempotency_key="val-sell-closed",
                    legs=(
                        JournalLegInput("CASH", "DEBIT", Decimal("7500"), "INR"),
                        JournalLegInput(
                            "ASSET_POSITION", "CREDIT", Decimal("5000"), "INR",
                            instrument_id=inst_closed_id, quantity=Decimal("5"), unit_price=Decimal("1500"),
                        ),
                        JournalLegInput("REALIZED_GAIN_LOSS", "CREDIT", Decimal("2500"), "INR"),
                    ),
                )
            )
            # Buy 2 shares of inst_usd @ 100 USD (FX = 84 -> 16,800 INR).
            await post.post_transaction(
                PostTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    account_id=a1_id,
                    txn_type="BUY",
                    trade_date=date(2026, 12, 6),
                    settlement_date=date(2026, 12, 6),
                    settlement_status="CONFIRMED",
                    effective_at=datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc),
                    currency="USD",
                    fx_rate_to_base=Decimal("84"),
                    gross_amount=Decimal("200"),
                    net_amount=Decimal("200"),
                    source_type="manual",
                    idempotency_key="val-buy-usd",
                    legs=(
                        JournalLegInput(
                            "ASSET_POSITION", "DEBIT", Decimal("200"), "USD",
                            fx_rate_to_base=Decimal("84"),
                            instrument_id=inst_usd_id, quantity=Decimal("2"), unit_price=Decimal("100"),
                        ),
                        JournalLegInput(
                            "CASH", "CREDIT", Decimal("200"), "USD",
                            fx_rate_to_base=Decimal("84"),
                        ),
                    ),
                )
            )
            # Dividend with tax on 2026-12-10 (to test reversal restatement later).
            div_res = await post.post_transaction(
                PostTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    account_id=a1_id,
                    txn_type="DIVIDEND",
                    trade_date=date(2026, 12, 10),
                    settlement_date=date(2026, 12, 10),
                    settlement_status="CONFIRMED",
                    effective_at=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc),
                    currency="INR",
                    gross_amount=Decimal("1000"),
                    net_amount=Decimal("900"),
                    source_type="manual",
                    idempotency_key="val-div-1",
                    fees=(
                        FeeInput(
                            fee_type="TDS",
                            is_tax=True,
                            capitalized_in_cost=False,
                            amount=Decimal("100"),
                            currency="INR",
                            journal_entry_line_no=2,
                        ),
                    ),
                    legs=(
                        JournalLegInput("CASH", "DEBIT", Decimal("900"), "INR"),
                        JournalLegInput("EXPENSE_TAX", "DEBIT", Decimal("100"), "INR"),
                        JournalLegInput("INCOME_DIVIDEND", "CREDIT", Decimal("1000"), "INR"),
                    ),
                )
            )
            div_txn_id = div_res.transaction_id

    val_date = date(2026, 12, 21)

    # 1. Missing prices & missing FX for USD cash -> INCOMPLETE, total_market_value=None.
    async with factory() as s:
        async with s.begin():
            res_inc = await PortfolioValuationService(s).compute_valuation(
                user_id=owner_id, portfolio_id=p_id, valuation_date=val_date
            )
            assert res_inc.completeness_status == "INCOMPLETE"
            assert res_inc.missing_price_count == 3  # 2 accounts inst_inr + 1 account inst_usd
            assert res_inc.missing_fx_count >= 1
            assert res_inc.total_market_value is None
            assert res_inc.unrealized_pnl is None
            assert res_inc.realized_pnl_cum == Decimal("2500.000000")

    # 2. Ingest unadjusted prices (and an adjusted price that must be ignored) + stale FX -> ESTIMATED.
    async with factory() as s:
        async with s.begin():
            md = MarketDataService(s)
            await md.ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_inr_id,
                    provider_code="nse_bhavcopy",
                    price_date=val_date,
                    price_timestamp=datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc),
                    interval="1D",
                    price_type="EOD_CLOSE",
                    is_adjusted=False,
                    close_price="1400.00",
                    currency="INR",
                )
            )
            await md.ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_inr_id,
                    provider_code="nse_bhavcopy",
                    price_date=val_date,
                    price_timestamp=datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc),
                    interval="1D",
                    price_type="EOD_CLOSE",
                    is_adjusted=True,
                    close_price="9999.00",
                    currency="INR",
                )
            )
            await md.ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_usd_id,
                    provider_code="nse_bhavcopy",
                    price_date=val_date,
                    price_timestamp=datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc),
                    interval="1D",
                    price_type="EOD_CLOSE",
                    is_adjusted=False,
                    close_price="120.00",
                    currency="USD",
                )
            )
            # Stale USD/INR rate (6 calendar days / 4+ business days old: 2026-12-15 -> 2026-12-21).
            await md.ingest_fx_rate(
                req=IngestFxRateRequest(
                    base_currency="USD",
                    quote_currency="INR",
                    rate="85.0000000000",
                    rate_date=date(2026, 12, 15),
                    rate_timestamp=datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc),
                    rate_type="REFERENCE_EOD",
                    provider_code="nse_bhavcopy",
                )
            )

    async with factory() as s:
        async with s.begin():
            res_est = await PortfolioValuationService(s).compute_valuation(
                user_id=owner_id, portfolio_id=p_id, valuation_date=val_date
            )
            assert res_est.completeness_status == "ESTIMATED"
            assert res_est.stale_fx_count >= 1
            assert res_est.missing_price_count == 0
            assert res_est.missing_fx_count == 0
            # 15 * 1400 (21,000) + 2 * 120 * 85 (20,400) = 41,400 INR valued_market_value.
            assert res_est.valued_market_value == Decimal("41400.000000")
            # Cash: 200,000 - 10,000 - 6,000 - 5,000 + 7,500 + 900 = 187,400 INR; -200 USD * 85 = -17,000 INR -> 170,400 INR.
            assert res_est.cash_value == Decimal("170400.000000")
            assert res_est.total_market_value == Decimal("211800.000000")
            assert res_est.dividends_cum == Decimal("1000.000000")
            assert res_est.taxes_cum == Decimal("100.000000")

    # 3. Fresh FX rate -> COMPLETE + idempotent upsert (still 1 row for val_date).
    async with factory() as s:
        async with s.begin():
            await MarketDataService(s).ingest_fx_rate(
                req=IngestFxRateRequest(
                    base_currency="USD",
                    quote_currency="INR",
                    rate="85.0000000000",
                    rate_date=val_date,
                    rate_timestamp=datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc),
                    rate_type="REFERENCE_EOD",
                    provider_code="nse_bhavcopy",
                )
            )
            res_cmp = await PortfolioValuationService(s).compute_valuation(
                user_id=owner_id, portfolio_id=p_id, valuation_date=val_date
            )
            assert res_cmp.completeness_status == "COMPLETE"
            assert res_cmp.stale_fx_count == 0
            assert res_cmp.stale_price_count == 0
            assert res_cmp.total_market_value == Decimal("211800.000000")

        val_rows = (
            await s.execute(
                select(PortfolioValuation).where(
                    PortfolioValuation.portfolio_id == p_id,
                    PortfolioValuation.valuation_date == val_date,
                )
            )
        ).scalars().all()
        assert len(val_rows) == 1

    # 4. Historical reversal after valuation was computed -> re-running restates cash, dividends, taxes.
    async with factory() as s:
        async with s.begin():
            await ReversalService(s).reverse_transaction(
                ReverseTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    transaction_id=div_txn_id,
                    notes="Reverse erroneous dividend",
                )
            )
            res_restated = await PortfolioValuationService(s).compute_valuation(
                user_id=owner_id, portfolio_id=p_id, valuation_date=val_date
            )
            assert res_restated.dividends_cum == Decimal("0.000000")
            assert res_restated.taxes_cum == Decimal("0.000000")
            assert res_restated.cash_value == Decimal("169500.000000")

    # 5. Missing historical PositionSnapshot -> raises MissingPositionSnapshotError explicitly.
    async with factory() as s:
        async with s.begin():
            await s.execute(
                text("DELETE FROM position_snapshots WHERE portfolio_id = :pid AND instrument_id = :iid"),
                {"pid": p_id, "iid": inst_usd_id},
            )
            with pytest.raises(MissingPositionSnapshotError):
                await PortfolioValuationService(s).compute_valuation(
                    user_id=owner_id, portfolio_id=p_id, valuation_date=val_date
                )

    # 6. Ownership isolation: unknown user gets NotFoundError.
    async with factory() as s:
        with pytest.raises(NotFoundError):
            await PortfolioValuationService(s).compute_valuation(
                user_id=UUID("99999999-9999-9999-9999-999999999999"),
                portfolio_id=p_id,
                valuation_date=val_date,
            )
