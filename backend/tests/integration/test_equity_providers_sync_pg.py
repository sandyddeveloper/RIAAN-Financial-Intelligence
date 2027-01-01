"""PostgreSQL 18 integration tests for Phase A4.1 equity providers, valuation precedence & immutability."""

from __future__ import annotations

import io
import socket
import zipfile
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from app.accounting.services.commands import JournalLegInput, PostTransactionCommand
from app.accounting.services.market_data_providers import (
    KeyringSecretCipher,
    MarketDataSyncService,
    NseBhavcopyAdapter,
    ProviderResilienceCoordinator,
    ProviderTransientError,
    SecureProviderHttpClient,
    YfinanceEquityAdapter,
    validate_provider_capabilities,
)
from app.accounting.services.posting_service import PostingService
from app.accounting.services.valuation_service import PortfolioValuationService
from app.accounting.types import SettlementStatus, SourceType, TxnType
from app.core.security import hash_password
from app.db.models.accounting import (
    Account,
    AssetCategory,
    FinancialInstrument,
    InstrumentIdentifier,
    MarketDataSyncRun,
    Portfolio,
    PriceHistory,
    TaxLot,
    TaxLotDisposal,
    Transaction,
    TransactionEntry,
)
from app.db.models.connections import DataProvider
from app.db.models.user import User
from cryptography.fernet import Fernet
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


def _public_dns(host: str, port: int, **_: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def _make_zip_bytes(filename: str, content: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, content.encode("utf-8"))
    return buf.getvalue()


async def _seed_a41_context(db_engine: AsyncEngine) -> dict[str, Any]:
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        async with s.begin():
            uid = uuid4()
            s.add(
                User(
                    id=uid,
                    email=f"a41_{uid.hex[:8]}@example.com",
                    password_hash=hash_password("StrongPass123!"),
                    display_name="A4.1 Equity User",
                    role="owner",
                    is_active=True,
                )
            )
            await s.flush()

            portfolio = Portfolio(
                user_id=uid,
                name="A4.1 Equity Portfolio",
                base_currency="INR",
                is_default=True,
            )
            s.add(portfolio)
            await s.flush()

            account = Account(
                user_id=uid,
                portfolio_id=portfolio.id,
                account_type="demat_equity",
                institution_name="Zerodha",
                label="Equity Demat",
                base_currency="INR",
            )
            s.add(account)
            await s.flush()

            eq_cat = (
                await s.execute(select(AssetCategory).where(AssetCategory.code == "IN_EQUITY"))
            ).scalar_one()

            tag = uid.hex[:6].upper()
            nse_sym = f"EQNSE{tag}"
            nse_isin = f"INE{uid.hex[:9].upper()}"
            uk_ticker = f"VOD{tag}.L"
            missing_ticker = f"MISS{tag}.NS"

            inst_nse = FinancialInstrument(
                category_id=eq_cat.id,
                canonical_symbol=nse_sym,
                name="A4.1 NSE Equity",
                exchange_code="NSE",
                currency="INR",
                quantity_scale=0,
                allows_fractional=False,
                valuation_basis="market_close",
                allows_short=False,
            )
            inst_uk = FinancialInstrument(
                category_id=eq_cat.id,
                canonical_symbol=uk_ticker,
                name="A4.1 UK Equity",
                exchange_code="LSE",
                currency="GBP",
                quantity_scale=0,
                allows_fractional=False,
                valuation_basis="market_close",
                allows_short=False,
            )
            inst_missing = FinancialInstrument(
                category_id=eq_cat.id,
                canonical_symbol=missing_ticker,
                name="A4.1 Missing Equity",
                exchange_code="NSE",
                currency="INR",
                quantity_scale=0,
                allows_fractional=False,
                valuation_basis="market_close",
                allows_short=False,
            )
            s.add_all([inst_nse, inst_uk, inst_missing])
            await s.flush()

            s.add_all(
                [
                    InstrumentIdentifier(
                        instrument_id=inst_nse.id,
                        id_type="nse_symbol",
                        id_value=nse_sym,
                        is_primary=True,
                    ),
                    InstrumentIdentifier(
                        instrument_id=inst_nse.id,
                        id_type="isin",
                        id_value=nse_isin,
                        is_primary=False,
                    ),
                    InstrumentIdentifier(
                        instrument_id=inst_nse.id,
                        id_type="yahoo_ticker",
                        id_value=f"{nse_sym}.NS",
                        is_primary=False,
                    ),
                    InstrumentIdentifier(
                        instrument_id=inst_uk.id,
                        id_type="yahoo_ticker",
                        id_value=uk_ticker,
                        is_primary=True,
                    ),
                    InstrumentIdentifier(
                        instrument_id=inst_missing.id,
                        id_type="yahoo_ticker",
                        id_value=missing_ticker,
                        is_primary=True,
                    ),
                ]
            )

            await s.execute(
                update(DataProvider)
                .where(DataProvider.code.in_(["nse_bhavcopy", "yfinance"]))
                .values(
                    circuit_state="closed",
                    consecutive_failures=0,
                    cooldown_until=None,
                    rate_limit_rpm=60,
                    rate_window_count=0,
                    rate_window_started_at=None,
                )
            )

    return {
        "user_id": uid,
        "portfolio_id": portfolio.id,
        "account_id": account.id,
        "inst_nse": inst_nse.id,
        "inst_uk": inst_uk.id,
        "inst_missing": inst_missing.id,
        "nse_sym": nse_sym,
        "nse_isin": nse_isin,
        "uk_ticker": uk_ticker,
        "missing_ticker": missing_ticker,
    }


async def test_a41_capabilities_nse_yfinance_sync_and_valuation_precedence_pg(
    db_engine: AsyncEngine,
) -> None:
    ctx = await _seed_a41_context(db_engine)
    uid = ctx["user_id"]
    pid = ctx["portfolio_id"]
    aid = ctx["account_id"]
    inst_nse: UUID = ctx["inst_nse"]
    inst_uk: UUID = ctx["inst_uk"]
    inst_missing: UUID = ctx["inst_missing"]
    nse_sym: str = ctx["nse_sym"]
    nse_isin: str = ctx["nse_isin"]
    uk_ticker: str = ctx["uk_ticker"]

    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    keyring = KeyringSecretCipher({1: Fernet.generate_key().decode("utf-8")}, primary_version=1)
    coord = ProviderResilienceCoordinator(factory, failure_threshold=20)
    svc = MarketDataSyncService(factory, keyring=keyring, resilience=coord)

    # 1. Verify migration 0010 seeded capabilities for nse_bhavcopy and yfinance
    async with factory() as s:
        nse_prov = (
            await s.execute(select(DataProvider).where(DataProvider.code == "nse_bhavcopy"))
        ).scalar_one()
        yf_prov = (
            await s.execute(select(DataProvider).where(DataProvider.code == "yfinance"))
        ).scalar_one()
        nse_caps = validate_provider_capabilities(nse_prov.capabilities_json)
        yf_caps = validate_provider_capabilities(yf_prov.capabilities_json)
        assert nse_caps.supports_historical_backfill is True
        assert nse_caps.max_lookback_days == 30
        assert yf_caps.supports_historical_backfill is True
        assert "DELAYED" in yf_caps.supported_price_types

    # 2. Post DEPOSIT + BUY for NSE equity so we can verify ledger immutability & valuation
    d_trade = date(2025, 1, 27)  # Confirmed NSE & LSE trading Monday (2025-01-26 was Sunday/Republic Day)
    async with factory() as s:
        poster = PostingService(s)
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.DEPOSIT,
                trade_date=date(2025, 1, 24),
                settlement_date=date(2025, 1, 24),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2025, 1, 24, 9, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("20000.00"),
                net_amount=Decimal("20000.00"),
                is_external_cash_flow=True,
                source_type=SourceType.MANUAL,
                idempotency_key="a41-dep",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("20000.00"), "INR"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("20000.00"), "INR"),
                ),
            )
        )
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.BUY,
                trade_date=d_trade,
                settlement_date=d_trade,
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2025, 1, 27, 9, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("10000.00"),
                net_amount=Decimal("10000.00"),
                source_type=SourceType.MANUAL,
                idempotency_key="a41-buy-nse",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("10000.00"),
                        "INR",
                        instrument_id=inst_nse,
                        quantity=Decimal("10"),
                        unit_price=Decimal("1000.00"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("10000.00"), "INR"),
                ),
            )
        )
        await s.commit()
        txn_count_before = (
            await s.execute(select(func.count(Transaction.id)).where(Transaction.portfolio_id == pid))
        ).scalar_one()
        entry_count_before = (
            await s.execute(
                select(func.count(TransactionEntry.id))
                .join(Transaction, TransactionEntry.transaction_id == Transaction.id)
                .where(Transaction.portfolio_id == pid)
            )
        ).scalar_one()

    # 3. NSE Bhavcopy sync across holiday (2025-01-26) + trading day (2025-01-27):
    #    Only 1 outbound HTTP call is made (for 2025-01-27), and EQ beats BE.
    nse_http_calls: list[str] = []
    udiff_csv = (
        "TradDt,TckrSymb,SctySrs,ISIN,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol\n"
        f"2025-01-27,{nse_sym},BE,{nse_isin},1040,1060,1030,1050.00,100\n"
        f"2025-01-27,{nse_sym},EQ,{nse_isin},1045,1100,1040,1080.00,50000\n"
    )
    nse_zip = _make_zip_bytes("BhavCopy_NSE_CM_0_0_0_20250127_F_0000.csv", udiff_csv)

    def _nse_handler(request: httpx.Request) -> httpx.Response:
        nse_http_calls.append(request.url.path)
        return httpx.Response(200, content=nse_zip)

    nse_adapter = NseBhavcopyAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"nsearchives.nseindia.com"}),
            transport=httpx.MockTransport(_nse_handler),
            dns_resolver=_public_dns,
        ),
        now_provider=lambda: datetime(2025, 1, 28, 14, 0, tzinfo=timezone.utc),
    )
    r_nse = await svc.sync_prices(
        user_id=uid,
        adapter=nse_adapter,
        instrument_ids=[inst_nse],
        preferred_id_types=("nse_symbol", "isin"),
        from_date=date(2025, 1, 26),
        to_date=date(2025, 1, 27),
    )
    assert r_nse.status == "COMPLETED"
    assert r_nse.ingested_count == 1
    assert len(nse_http_calls) == 1

    # Missing archive on confirmed trading day -> FAILED with ARCHIVE_MISSING_FOR_TRADING_DAY
    nse_404_adapter = NseBhavcopyAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"nsearchives.nseindia.com"}),
            transport=httpx.MockTransport(lambda _r: httpx.Response(404)),
            dns_resolver=_public_dns,
        ),
        now_provider=lambda: datetime(2025, 1, 28, 14, 0, tzinfo=timezone.utc),
    )
    with pytest.raises(ProviderTransientError) as exc_nse_404:
        await svc.sync_prices(
            user_id=uid,
            adapter=nse_404_adapter,
            instrument_ids=[inst_nse],
            preferred_id_types=("nse_symbol",),
            from_date=date(2025, 1, 27),
            to_date=date(2025, 1, 27),
            fail_fast=False,
        )
    assert exc_nse_404.value.failure_category == "ARCHIVE_MISSING_FOR_TRADING_DAY"
    async with factory() as s:
        run_404 = await s.get(MarketDataSyncRun, getattr(exc_nse_404.value, "sync_run_id"))
        assert run_404 is not None and run_404.status == "FAILED"

    # 4. YfinanceEquityAdapter mixed batch: UK GBp->GBP + missing NSE ticker (fail_fast=False -> PARTIAL)
    ts_uk = int(datetime(2025, 1, 27, 9, 0, tzinfo=timezone.utc).timestamp())

    def _yf_handler(request: httpx.Request) -> httpx.Response:
        if uk_ticker in request.url.path:
            return httpx.Response(
                200,
                json={
                    "chart": {
                        "result": [
                            {
                                "meta": {"exchangeName": "LSE", "currency": "GBp"},
                                "timestamp": [ts_uk],
                                "indicators": {
                                    "quote": [
                                        {
                                            "open": [1500],
                                            "high": [1540],
                                            "low": [1490],
                                            "close": [1525],
                                            "volume": [1000],
                                        }
                                    ],
                                    "adjclose": [{"adjclose": [999]}],
                                },
                            }
                        ],
                        "error": None,
                    }
                },
            )
        return httpx.Response(404)

    yf_adapter = YfinanceEquityAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"query1.finance.yahoo.com"}),
            transport=httpx.MockTransport(_yf_handler),
            dns_resolver=_public_dns,
        ),
        expected_currencies={inst_uk: "GBP", inst_missing: "INR"},
    )
    r_yf = await svc.sync_prices(
        user_id=uid,
        adapter=yf_adapter,
        instrument_ids=[inst_uk, inst_missing],
        preferred_id_types=("yahoo_ticker",),
        from_date=d_trade,
        to_date=d_trade,
        fail_fast=False,
    )
    assert r_yf.status == "PARTIAL"
    assert (r_yf.requested_count, r_yf.ingested_count, r_yf.skipped_count, r_yf.error_count) == (
        2,
        1,
        0,
        1,
    )

    # 5. Valuation price-type & cross-provider precedence:
    #    - Same provider (yfinance): EOD_CLOSE (10:00 UTC) beats a later DELAYED quote (11:00 UTC)
    #    - Cross-provider: nse_bhavcopy (priority 100) beats yfinance (priority 70)
    async with factory() as s:
        s.add_all(
            [
                PriceHistory(
                    instrument_id=inst_nse,
                    provider_id=yf_prov.id,
                    price_timestamp=datetime(2025, 1, 27, 10, 0, tzinfo=timezone.utc),
                    price_date=d_trade,
                    interval="1D",
                    price_type="EOD_CLOSE",
                    is_adjusted=False,
                    close_price=Decimal("1070.00"),
                    currency="INR",
                    fetched_at=datetime.now(timezone.utc),
                ),
                PriceHistory(
                    instrument_id=inst_nse,
                    provider_id=yf_prov.id,
                    price_timestamp=datetime(2025, 1, 27, 11, 0, tzinfo=timezone.utc),
                    price_date=d_trade,
                    interval="1D",
                    price_type="DELAYED",
                    is_adjusted=False,
                    close_price=Decimal("1099.00"),
                    currency="INR",
                    fetched_at=datetime.now(timezone.utc),
                ),
            ]
        )
        await s.commit()

        val_svc = PortfolioValuationService(s)
        # With nse_bhavcopy present, nse_bhavcopy (1080.00) wins via provider priority
        val_res = await val_svc.preview_holdings_valuation(
            user_id=uid,
            portfolio_id=pid,
            valuation_date=d_trade,
            as_of_ts=datetime(2025, 1, 27, 12, 0, tzinfo=timezone.utc),
        )
        assert val_res.holdings[0].price_source == "nse_bhavcopy"
        assert val_res.holdings[0].market_price_native == Decimal("1080.000000")

        # Same-provider EOD_CLOSE vs later DELAYED check using inst_uk (only yfinance rows):
        # Add a later DELAYED quote on 2025-01-27 for inst_uk -> EOD_CLOSE (15.25) must still win!
        s.add(
            PriceHistory(
                instrument_id=inst_uk,
                provider_id=yf_prov.id,
                price_timestamp=datetime(2025, 1, 27, 17, 0, tzinfo=timezone.utc),
                price_date=d_trade,
                interval="1D",
                price_type="DELAYED",
                is_adjusted=False,
                close_price=Decimal("99.99"),
                currency="GBP",
                fetched_at=datetime.now(timezone.utc),
            )
        )
        await s.commit()

        best_uk = await val_svc._find_best_price(
            instrument_id=inst_uk,
            valuation_date=d_trade,
            as_of_ts=datetime(2025, 1, 27, 18, 0, tzinfo=timezone.utc),
            max_lookback_days=7,
        )
        assert best_uk is not None
        assert best_uk.price_type == "EOD_CLOSE"
        assert best_uk.close_price == Decimal("15.250000")

    # 5b. Unfinished Yahoo session guard in PG18 (2025-01-28 LSE closes at 16:30 UTC):
    #     Before close (16:00 UTC), allow_delayed=False defers (0 ingested),
    #     allow_delayed=True ingests DELAYED, and at close (16:30 UTC) EOD_CLOSE is ingested & wins.
    d_next = date(2025, 1, 28)
    ts_uk_next = int(datetime(2025, 1, 28, 15, 30, tzinfo=timezone.utc).timestamp())

    def _yf_next_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "chart": {
                    "result": [
                        {
                            "meta": {"exchangeName": "LSE", "currency": "GBp"},
                            "timestamp": [ts_uk_next],
                            "indicators": {
                                "quote": [
                                    {
                                        "open": [1600],
                                        "high": [1620],
                                        "low": [1590],
                                        "close": [1610],
                                        "volume": [200],
                                    }
                                ]
                            },
                        }
                    ],
                    "error": None,
                }
            },
        )

    yf_deferred = YfinanceEquityAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"query1.finance.yahoo.com"}),
            transport=httpx.MockTransport(_yf_next_handler),
            dns_resolver=_public_dns,
        ),
        expected_currencies={inst_uk: "GBP"},
        allow_delayed=False,
        now_provider=lambda: datetime(2025, 1, 28, 16, 0, tzinfo=timezone.utc),
    )
    r_def = await svc.sync_prices(
        user_id=uid,
        adapter=yf_deferred,
        instrument_ids=[inst_uk],
        preferred_id_types=("yahoo_ticker",),
        from_date=d_next,
        to_date=d_next,
    )
    assert r_def.status == "COMPLETED"
    assert r_def.ingested_count == 0

    yf_delayed = YfinanceEquityAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"query1.finance.yahoo.com"}),
            transport=httpx.MockTransport(_yf_next_handler),
            dns_resolver=_public_dns,
        ),
        expected_currencies={inst_uk: "GBP"},
        allow_delayed=True,
        now_provider=lambda: datetime(2025, 1, 28, 16, 0, tzinfo=timezone.utc),
    )
    r_del = await svc.sync_prices(
        user_id=uid,
        adapter=yf_delayed,
        instrument_ids=[inst_uk],
        preferred_id_types=("yahoo_ticker",),
        from_date=d_next,
        to_date=d_next,
    )
    assert r_del.status == "COMPLETED"
    assert r_del.ingested_count == 1

    yf_closed = YfinanceEquityAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"query1.finance.yahoo.com"}),
            transport=httpx.MockTransport(_yf_next_handler),
            dns_resolver=_public_dns,
        ),
        expected_currencies={inst_uk: "GBP"},
        allow_delayed=False,
        now_provider=lambda: datetime(2025, 1, 28, 16, 30, tzinfo=timezone.utc),
    )
    r_cls = await svc.sync_prices(
        user_id=uid,
        adapter=yf_closed,
        instrument_ids=[inst_uk],
        preferred_id_types=("yahoo_ticker",),
        from_date=d_next,
        to_date=d_next,
    )
    assert r_cls.status == "COMPLETED"
    assert r_cls.ingested_count == 1

    async with factory() as s:
        val_svc = PortfolioValuationService(s)
        best_next = await val_svc._find_best_price(
            instrument_id=inst_uk,
            valuation_date=d_next,
            as_of_ts=datetime(2025, 1, 28, 17, 0, tzinfo=timezone.utc),
            max_lookback_days=7,
        )
        assert best_next is not None
        assert best_next.price_type == "EOD_CLOSE"
        assert best_next.price_timestamp == datetime(2025, 1, 28, 16, 30, tzinfo=timezone.utc)

        # 6. Ledger & tax-lot immutability check
        assert (
            await s.execute(select(func.count(Transaction.id)).where(Transaction.portfolio_id == pid))
        ).scalar_one() == txn_count_before
        assert (
            await s.execute(
                select(func.count(TransactionEntry.id))
                .join(Transaction, TransactionEntry.transaction_id == Transaction.id)
                .where(Transaction.portfolio_id == pid)
            )
        ).scalar_one() == entry_count_before
        assert (
            await s.execute(select(func.count(TaxLot.id)).where(TaxLot.portfolio_id == pid))
        ).scalar_one() == 0
        assert (
            await s.execute(
                select(func.count(TaxLotDisposal.id)).where(TaxLotDisposal.portfolio_id == pid)
            )
        ).scalar_one() == 0
