"""PostgreSQL 18 integration tests for Stage 5 Return Metrics (XIRR, CAGR, TWR, MWR)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from app.accounting.schemas.market_data import IngestPriceRequest
from app.accounting.services.commands import JournalLegInput, PostTransactionCommand
from app.accounting.services.market_data_service import MarketDataService
from app.accounting.services.posting_service import PostingService
from app.accounting.services.valuation_service import PortfolioValuationService
from app.core.security import hash_password
from app.db.models.accounting import Account, AssetCategory, FinancialInstrument, Portfolio
from app.db.models.user import User
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


async def _seed_return_fixture(
    engine: AsyncEngine,
) -> tuple[UUID, UUID, UUID, UUID]:
    """Seed owner, portfolio, account, and INFY instrument."""
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    owner_id, p_id, a_id, inst_id = uuid4(), uuid4(), uuid4(), uuid4()
    async with factory() as session:
        async with session.begin():
            await session.execute(
                text(
                    "TRUNCATE TABLE "
                    "reconciliation_records, portfolio_valuations, position_snapshots, "
                    "price_history, currency_exchange_rates, cash_balances, dividend_records, "
                    "transaction_fees, transaction_entries, corporate_action_applications, "
                    "import_records, transactions, external_imports, corporate_actions, "
                    "instrument_identifiers, financial_instruments, accounts, portfolios, "
                    "audit_events, auth_sessions, broker_connections, user_settings, users "
                    "RESTART IDENTITY CASCADE"
                )
            )
            session.add(
                User(
                    id=owner_id,
                    email="ret_owner@riaan.local",
                    display_name="Return Owner",
                    password_hash=hash_password("StrongPass123!"),
                    role="owner",
                    is_active=True,
                )
            )
            await session.flush()
            session.add(
                Portfolio(
                    id=p_id,
                    user_id=owner_id,
                    name="ReturnPort",
                    base_currency="INR",
                    is_default=True,
                    is_active=True,
                )
            )
            await session.flush()
            session.add(
                Account(
                    id=a_id,
                    user_id=owner_id,
                    portfolio_id=p_id,
                    account_type="demat_equity",
                    institution_name="Zerodha",
                    label="Main",
                    base_currency="INR",
                    is_active=True,
                )
            )
            cat = (
                await session.execute(
                    select(AssetCategory).where(AssetCategory.code == "IN_EQUITY")
                )
            ).scalar_one()
            session.add(
                FinancialInstrument(
                    id=inst_id,
                    category_id=cat.id,
                    canonical_symbol="INFY",
                    name="Infosys Ltd",
                    exchange_code="NSE",
                    currency="INR",
                    allows_fractional=False,
                    quantity_scale=0,
                    valuation_basis="market_close",
                    allows_short=False,
                )
            )
    return owner_id, p_id, a_id, inst_id


async def test_return_metrics_twr_cagr_xirr_mwr_boundary_and_incomplete_pg(
    db_engine: AsyncEngine,
) -> None:
    owner_id, p_id, a_id, inst_id = await _seed_return_fixture(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    # 1. Day 0 (2026-01-01): same-day flows (+150k deposit, -50k withdrawal -> net +100k), buy 100 INFY @ 1000.
    async with factory() as session:
        async with session.begin():
            post = PostingService(session)
            await post.post_transaction(
                PostTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    account_id=a_id,
                    txn_type="DEPOSIT",
                    trade_date=date(2026, 1, 1),
                    settlement_date=date(2026, 1, 1),
                    settlement_status="CONFIRMED",
                    effective_at=datetime(2026, 1, 1, 9, 30, tzinfo=timezone.utc),
                    currency="INR",
                    gross_amount=Decimal("150000"),
                    net_amount=Decimal("150000"),
                    is_external_cash_flow=True,
                    source_type="manual",
                    idempotency_key="ret-dep-1",
                    legs=(
                        JournalLegInput("CASH", "DEBIT", Decimal("150000"), "INR"),
                        JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("150000"), "INR"),
                    ),
                )
            )
            await post.post_transaction(
                PostTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    account_id=a_id,
                    txn_type="WITHDRAWAL",
                    trade_date=date(2026, 1, 1),
                    settlement_date=date(2026, 1, 1),
                    settlement_status="CONFIRMED",
                    effective_at=datetime(2026, 1, 1, 9, 45, tzinfo=timezone.utc),
                    currency="INR",
                    gross_amount=Decimal("50000"),
                    net_amount=Decimal("50000"),
                    is_external_cash_flow=True,
                    source_type="manual",
                    idempotency_key="ret-wd-1",
                    legs=(
                        JournalLegInput("EXTERNAL_CAPITAL", "DEBIT", Decimal("50000"), "INR"),
                        JournalLegInput("CASH", "CREDIT", Decimal("50000"), "INR"),
                    ),
                )
            )
            await post.post_transaction(
                PostTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    account_id=a_id,
                    txn_type="BUY",
                    trade_date=date(2026, 1, 1),
                    settlement_date=date(2026, 1, 1),
                    settlement_status="CONFIRMED",
                    effective_at=datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc),
                    currency="INR",
                    gross_amount=Decimal("100000"),
                    net_amount=Decimal("100000"),
                    source_type="manual",
                    idempotency_key="ret-buy-1",
                    legs=(
                        JournalLegInput(
                            "ASSET_POSITION",
                            "DEBIT",
                            Decimal("100000"),
                            "INR",
                            instrument_id=inst_id,
                            quantity=Decimal("100"),
                            unit_price=Decimal("1000"),
                        ),
                        JournalLegInput("CASH", "CREDIT", Decimal("100000"), "INR"),
                    ),
                )
            )
            await MarketDataService(session).ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_id,
                    provider_code="nse_bhavcopy",
                    price_date=date(2026, 1, 1),
                    price_timestamp=datetime(2026, 1, 1, 18, 0, tzinfo=timezone.utc),
                    price_type="EOD_CLOSE",
                    close_price=Decimal("1000"),
                    currency="INR",
                )
            )
            v0 = await PortfolioValuationService(session).compute_valuation(
                user_id=owner_id,
                portfolio_id=p_id,
                valuation_date=date(2026, 1, 1),
            )
            assert v0.total_market_value == Decimal("100000.000000")
            assert v0.twr_cumulative == Decimal("0.00000000")
            assert v0.mwr_cumulative == Decimal("0.00000000")
            assert v0.xirr is None
            assert v0.cagr is None

    # 2. Day 180 (2026-06-30): price 1,100 (+10% -> 110,000), single initial investment -> CAGR & XIRR populated!
    async with factory() as session:
        async with session.begin():
            await MarketDataService(session).ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_id,
                    provider_code="nse_bhavcopy",
                    price_date=date(2026, 6, 30),
                    price_timestamp=datetime(2026, 6, 30, 18, 0, tzinfo=timezone.utc),
                    price_type="EOD_CLOSE",
                    close_price=Decimal("1100"),
                    currency="INR",
                )
            )
            v1_pre = await PortfolioValuationService(session).compute_valuation(
                user_id=owner_id,
                portfolio_id=p_id,
                valuation_date=date(2026, 6, 30),
            )
            assert v1_pre.twr_cumulative == Decimal("0.10000000")
            assert v1_pre.mwr_cumulative == Decimal("0.10000000")
            assert v1_pre.cagr is not None and v1_pre.cagr > Decimal("0.20")
            assert v1_pre.xirr == v1_pre.cagr  # Single initial investment -> XIRR == CAGR!

            # Now deposit 55,000 EOD on 2026-06-30 and buy 50 INFY @ 1100, then recompute 2026-06-30 snapshot.
            post = PostingService(session)
            await post.post_transaction(
                PostTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    account_id=a_id,
                    txn_type="DEPOSIT",
                    trade_date=date(2026, 6, 30),
                    settlement_date=date(2026, 6, 30),
                    settlement_status="CONFIRMED",
                    effective_at=datetime(2026, 6, 30, 19, 0, tzinfo=timezone.utc),
                    currency="INR",
                    gross_amount=Decimal("55000"),
                    net_amount=Decimal("55000"),
                    is_external_cash_flow=True,
                    source_type="manual",
                    idempotency_key="ret-dep-2",
                    legs=(
                        JournalLegInput("CASH", "DEBIT", Decimal("55000"), "INR"),
                        JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("55000"), "INR"),
                    ),
                )
            )
            await post.post_transaction(
                PostTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    account_id=a_id,
                    txn_type="BUY",
                    trade_date=date(2026, 6, 30),
                    settlement_date=date(2026, 6, 30),
                    settlement_status="CONFIRMED",
                    effective_at=datetime(2026, 6, 30, 19, 5, tzinfo=timezone.utc),
                    currency="INR",
                    gross_amount=Decimal("55000"),
                    net_amount=Decimal("55000"),
                    source_type="manual",
                    idempotency_key="ret-buy-2",
                    legs=(
                        JournalLegInput(
                            "ASSET_POSITION",
                            "DEBIT",
                            Decimal("55000"),
                            "INR",
                            instrument_id=inst_id,
                            quantity=Decimal("50"),
                            unit_price=Decimal("1100"),
                        ),
                        JournalLegInput("CASH", "CREDIT", Decimal("55000"), "INR"),
                    ),
                )
            )
            v1_post = await PortfolioValuationService(session).compute_valuation(
                user_id=owner_id,
                portfolio_id=p_id,
                valuation_date=date(2026, 6, 30),
            )
            assert v1_post.total_market_value == Decimal("165000.000000")
            assert v1_post.twr_cumulative == Decimal("0.10000000")
            assert v1_post.cagr is None  # Second external flow disqualifies CAGR!

    # 3. Day 365 (2027-01-01): price 1,320 (+20% -> 198,000), TWR = 1.10 * 1.20 - 1 = 0.32000000.
    async with factory() as session:
        async with session.begin():
            await MarketDataService(session).ingest_price(
                req=IngestPriceRequest(
                    instrument_id=inst_id,
                    provider_code="nse_bhavcopy",
                    price_date=date(2027, 1, 1),
                    price_timestamp=datetime(2027, 1, 1, 18, 0, tzinfo=timezone.utc),
                    price_type="EOD_CLOSE",
                    close_price=Decimal("1320"),
                    currency="INR",
                )
            )
            v2 = await PortfolioValuationService(session).compute_valuation(
                user_id=owner_id,
                portfolio_id=p_id,
                valuation_date=date(2027, 1, 1),
            )
            assert v2.total_market_value == Decimal("198000.000000")
            assert v2.twr_cumulative == Decimal("0.32000000")
            assert v2.cagr is None
            # Exact XIRR & compounded MWR for: -100,000 (2026-01-01), -55,000 (2026-06-30, t=180/365), +198,000 (2027-01-01, t=365/365).
            assert v2.xirr is not None
            assert v2.mwr_cumulative is not None
            expected_mwr_v2 = (
                (Decimal("1") + v2.xirr) ** (Decimal("365") / Decimal("365")) - Decimal("1")
            ).quantize(Decimal("0.00000001"))
            assert v2.mwr_cumulative == v2.xirr == expected_mwr_v2
            # Verify exact NPV(v2.xirr) ~ 0
            t180 = Decimal("180") / Decimal("365")
            npv_v2 = (
                Decimal("-100000")
                + Decimal("-55000") / ((Decimal("1") + v2.xirr) ** t180)
                + Decimal("198000") / (Decimal("1") + v2.xirr)
            )
            assert abs(npv_v2) < Decimal("0.01")

    # 4. Incomplete valuation (2027-02-01, no price within 7 days) -> all 4 return metrics MUST be None.
    async with factory() as session:
        async with session.begin():
            v_inc = await PortfolioValuationService(session).compute_valuation(
                user_id=owner_id,
                portfolio_id=p_id,
                valuation_date=date(2027, 2, 1),
            )
            assert v_inc.completeness_status == "INCOMPLETE"
            assert v_inc.xirr is None
            assert v_inc.cagr is None
            assert v_inc.twr_cumulative is None
            assert v_inc.mwr_cumulative is None
