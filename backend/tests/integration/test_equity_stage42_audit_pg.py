"""Phase A4.2 Final Audit: Multi-market equity sync, deterministic cutoffs, tenant isolation & ledger immutability."""

from __future__ import annotations

import io
import socket
import ssl
import zipfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from app.accounting.schemas.market_data import IngestFxRateRequest
from app.accounting.services.commands import JournalLegInput, PostTransactionCommand
from app.accounting.services.market_data_providers import (
    KeyringSecretCipher,
    MarketDataProviderManagementService,
    MarketDataSyncService,
    NseBhavcopyAdapter,
    ProviderDataValidationError,
    ProviderResilienceCoordinator,
    ProviderSsrfBlockedError,
    ProviderTransientError,
    SecureProviderHttpClient,
    YfinanceEquityAdapter,
)
from app.accounting.services.market_data_service import MarketDataService
from app.accounting.services.posting_service import PostingService
from app.accounting.services.valuation_service import PortfolioValuationService
from app.accounting.types import SettlementStatus, SourceType, TxnType
from app.core.exceptions import NotFoundError
from app.core.security import hash_password
from app.db.models.accounting import (
    Account,
    AssetCategory,
    FinancialInstrument,
    InstrumentIdentifier,
    MarketDataSyncRun,
    Portfolio,
    PortfolioValuation,
    PositionSnapshot,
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


async def _snapshot_protected_tables(
    s: AsyncSession, portfolio_id: UUID
) -> dict[str, Any]:
    txns = list(
        (
            await s.execute(
                select(Transaction.id, Transaction.status, Transaction.net_amount)
                .where(Transaction.portfolio_id == portfolio_id)
                .order_by(Transaction.id)
            )
        ).all()
    )
    entries = list(
        (
            await s.execute(
                select(
                    TransactionEntry.id,
                    TransactionEntry.direction,
                    TransactionEntry.base_amount,
                )
                .join(Transaction, TransactionEntry.transaction_id == Transaction.id)
                .where(Transaction.portfolio_id == portfolio_id)
                .order_by(TransactionEntry.id)
            )
        ).all()
    )
    snaps = list(
        (
            await s.execute(
                select(
                    PositionSnapshot.id,
                    PositionSnapshot.quantity,
                    PositionSnapshot.avg_cost_base,
                )
                .where(PositionSnapshot.portfolio_id == portfolio_id)
                .order_by(PositionSnapshot.id)
            )
        ).all()
    )
    lots = list(
        (
            await s.execute(
                select(TaxLot.id, TaxLot.remaining_qty)
                .where(TaxLot.portfolio_id == portfolio_id)
                .order_by(TaxLot.id)
            )
        ).all()
    )
    disposals = list(
        (
            await s.execute(
                select(TaxLotDisposal.id, TaxLotDisposal.disposed_qty)
                .where(TaxLotDisposal.portfolio_id == portfolio_id)
                .order_by(TaxLotDisposal.id)
            )
        ).all()
    )
    vals = list(
        (
            await s.execute(
                select(
                    PortfolioValuation.id,
                    PortfolioValuation.valuation_date,
                    PortfolioValuation.total_market_value,
                )
                .where(PortfolioValuation.portfolio_id == portfolio_id)
                .order_by(PortfolioValuation.id)
            )
        ).all()
    )
    return {
        "txns": [tuple(r) for r in txns],
        "entries": [tuple(r) for r in entries],
        "snaps": [tuple(r) for r in snaps],
        "lots": [tuple(r) for r in lots],
        "disposals": [tuple(r) for r in disposals],
        "vals": [tuple(r) for r in vals],
    }


async def _seed_a42_context(db_engine: AsyncEngine) -> dict[str, Any]:
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        async with s.begin():
            uid_a = uuid4()
            uid_b = uuid4()
            s.add_all(
                [
                    User(
                        id=uid_a,
                        email=f"a42_owner_a_{uid_a.hex[:8]}@example.com",
                        password_hash=hash_password("StrongPass123!"),
                        display_name="Owner A",
                        role="owner",
                        is_active=True,
                    ),
                    User(
                        id=uid_b,
                        email=f"a42_owner_b_{uid_b.hex[:8]}@example.com",
                        password_hash=hash_password("StrongPass123!"),
                        display_name="Owner B",
                        role="owner",
                        is_active=True,
                    ),
                ]
            )
            await s.flush()

            port_a = Portfolio(
                user_id=uid_a,
                name="A4.2 Multi-Market Portfolio A",
                base_currency="INR",
                is_default=True,
            )
            port_b = Portfolio(
                user_id=uid_b,
                name="A4.2 Portfolio B",
                base_currency="INR",
                is_default=True,
            )
            s.add_all([port_a, port_b])
            await s.flush()

            acc_a = Account(
                user_id=uid_a,
                portfolio_id=port_a.id,
                account_type="demat_equity",
                institution_name="GlobalBroker",
                label="Multi-Market Equity",
                base_currency="INR",
            )
            s.add(acc_a)
            await s.flush()

            eq_cat = (
                await s.execute(select(AssetCategory).where(AssetCategory.code == "IN_EQUITY"))
            ).scalar_one()

            tag = uid_a.hex[:6].upper()
            nse_sym = f"A42NSE{tag}"
            nse_isin = f"INE{uid_a.hex[:9].upper()}"
            bse_ticker = f"500{uid_a.int % 900 + 100}.BO"
            us_ticker = f"US{tag}"
            uk_ticker = f"UK{tag}.L"

            inst_nse = FinancialInstrument(
                category_id=eq_cat.id,
                canonical_symbol=nse_sym,
                name="A4.2 NSE Equity",
                exchange_code="NSE",
                currency="INR",
                quantity_scale=0,
                allows_fractional=False,
                valuation_basis="market_close",
                allows_short=False,
            )
            inst_bse = FinancialInstrument(
                category_id=eq_cat.id,
                canonical_symbol=bse_ticker,
                name="A4.2 BSE Equity",
                exchange_code="BSE",
                currency="INR",
                quantity_scale=0,
                allows_fractional=False,
                valuation_basis="market_close",
                allows_short=False,
            )
            inst_us = FinancialInstrument(
                category_id=eq_cat.id,
                canonical_symbol=us_ticker,
                name="A4.2 US Equity",
                exchange_code="NASDAQ",
                currency="USD",
                quantity_scale=0,
                allows_fractional=False,
                valuation_basis="market_close",
                allows_short=False,
            )
            inst_uk = FinancialInstrument(
                category_id=eq_cat.id,
                canonical_symbol=uk_ticker,
                name="A4.2 UK Equity",
                exchange_code="LSE",
                currency="GBP",
                quantity_scale=0,
                allows_fractional=False,
                valuation_basis="market_close",
                allows_short=False,
            )
            s.add_all([inst_nse, inst_bse, inst_us, inst_uk])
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
                        instrument_id=inst_bse.id,
                        id_type="yahoo_ticker",
                        id_value=bse_ticker,
                        is_primary=True,
                    ),
                    InstrumentIdentifier(
                        instrument_id=inst_us.id,
                        id_type="yahoo_ticker",
                        id_value=us_ticker,
                        is_primary=True,
                    ),
                    InstrumentIdentifier(
                        instrument_id=inst_uk.id,
                        id_type="yahoo_ticker",
                        id_value=uk_ticker,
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
                    rate_limit_rpm=120,
                    rate_window_count=0,
                    rate_window_started_at=None,
                )
            )

    return {
        "uid_a": uid_a,
        "uid_b": uid_b,
        "port_a": port_a.id,
        "port_b": port_b.id,
        "acc_a": acc_a.id,
        "inst_nse": inst_nse.id,
        "inst_bse": inst_bse.id,
        "inst_us": inst_us.id,
        "inst_uk": inst_uk.id,
        "nse_sym": nse_sym,
        "nse_isin": nse_isin,
        "bse_ticker": bse_ticker,
        "us_ticker": us_ticker,
        "uk_ticker": uk_ticker,
    }


async def test_a42_multi_market_cutoffs_tenant_isolation_and_immutability_pg(
    db_engine: AsyncEngine,
) -> None:
    ctx = await _seed_a42_context(db_engine)
    uid_a: UUID = ctx["uid_a"]
    uid_b: UUID = ctx["uid_b"]
    port_a: UUID = ctx["port_a"]
    acc_a: UUID = ctx["acc_a"]
    inst_nse: UUID = ctx["inst_nse"]
    inst_bse: UUID = ctx["inst_bse"]
    inst_us: UUID = ctx["inst_us"]
    inst_uk: UUID = ctx["inst_uk"]
    nse_sym: str = ctx["nse_sym"]
    nse_isin: str = ctx["nse_isin"]
    bse_ticker: str = ctx["bse_ticker"]
    us_ticker: str = ctx["us_ticker"]
    uk_ticker: str = ctx["uk_ticker"]

    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    keyring = KeyringSecretCipher({1: Fernet.generate_key().decode("utf-8")}, primary_version=1)
    coord = ProviderResilienceCoordinator(factory, failure_threshold=20)
    sync_svc = MarketDataSyncService(factory, keyring=keyring, resilience=coord)

    # 1. Post initial cash deposit & BUY transactions for NSE, BSE, US, and UK holdings
    #    Cash deposited: 200,000 INR
    #    - NSE: 10 units @ 1,000 INR = 10,000 INR
    #    - BSE: 20 units @ 500 INR = 10,000 INR
    #    - US:  10 units @ 100 USD (FX 80 INR/USD -> 80,000 INR)
    #    - UK:  10 units @ 20 GBP (FX 100 INR/GBP -> 20,000 INR)
    #    Remaining cash: 200,000 - 120,000 = 80,000 INR
    d_buy = date(2024, 11, 27)
    async with factory() as s:
        poster = PostingService(s)
        for dep_key, dep_amt, dep_ccy, dep_fx in [
            ("a42-dep-inr", Decimal("100000.00"), "INR", Decimal("1")),
            ("a42-dep-usd", Decimal("1000.00"), "USD", Decimal("80")),
            ("a42-dep-gbp", Decimal("200.00"), "GBP", Decimal("100")),
        ]:
            await poster.post_transaction(
                PostTransactionCommand(
                    user_id=uid_a,
                    portfolio_id=port_a,
                    account_id=acc_a,
                    txn_type=TxnType.DEPOSIT,
                    trade_date=date(2024, 11, 25),
                    settlement_date=date(2024, 11, 25),
                    settlement_status=SettlementStatus.CONFIRMED,
                    effective_at=datetime(2024, 11, 25, 9, 0, tzinfo=timezone.utc),
                    currency=dep_ccy,
                    fx_rate_to_base=dep_fx,
                    gross_amount=dep_amt,
                    net_amount=dep_amt,
                    is_external_cash_flow=True,
                    source_type=SourceType.MANUAL,
                    idempotency_key=dep_key,
                    legs=(
                        JournalLegInput("CASH", "DEBIT", dep_amt, dep_ccy),
                        JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", dep_amt, dep_ccy),
                    ),
                )
            )
        for key, iid, qty, px_native, ccy, fx_r in [
            ("a42-buy-nse", inst_nse, Decimal("10"), Decimal("1000"), "INR", Decimal("1")),
            ("a42-buy-bse", inst_bse, Decimal("20"), Decimal("500"), "INR", Decimal("1")),
            ("a42-buy-us", inst_us, Decimal("10"), Decimal("100"), "USD", Decimal("80")),
            ("a42-buy-uk", inst_uk, Decimal("10"), Decimal("20"), "GBP", Decimal("100")),
        ]:
            amt_native = qty * px_native
            await poster.post_transaction(
                PostTransactionCommand(
                    user_id=uid_a,
                    portfolio_id=port_a,
                    account_id=acc_a,
                    txn_type=TxnType.BUY,
                    trade_date=d_buy,
                    settlement_date=d_buy,
                    settlement_status=SettlementStatus.CONFIRMED,
                    effective_at=datetime(2024, 11, 27, 9, 0, tzinfo=timezone.utc),
                    currency=ccy,
                    fx_rate_to_base=fx_r,
                    gross_amount=amt_native,
                    net_amount=amt_native,
                    source_type=SourceType.MANUAL,
                    idempotency_key=key,
                    legs=(
                        JournalLegInput(
                            "ASSET_POSITION",
                            "DEBIT",
                            amt_native,
                            ccy,
                            instrument_id=iid,
                            quantity=qty,
                            unit_price=px_native,
                        ),
                        JournalLegInput("CASH", "CREDIT", amt_native, ccy),
                    ),
                )
            )
        # Seed USD/INR (85.00) and GBP/INR (105.00) FX rates for all valuation dates
        md_svc = MarketDataService(s)
        for fx_dt in (date(2024, 11, 29), date(2025, 1, 15), date(2025, 7, 1)):
            for base_ccy, rate_val in (("USD", Decimal("85.00")), ("GBP", Decimal("105.00"))):
                await md_svc.ingest_fx_rate(
                    req=IngestFxRateRequest(
                        base_currency=base_ccy,
                        quote_currency="INR",
                        provider_code="rbi_dbie",
                        rate_timestamp=datetime(
                            fx_dt.year, fx_dt.month, fx_dt.day, 8, 0, tzinfo=timezone.utc
                        ),
                        rate_date=fx_dt,
                        rate=rate_val,
                        rate_type="REFERENCE_EOD",
                        fetched_at=datetime.now(timezone.utc),
                    )
                )
        await s.commit()
        baseline = await _snapshot_protected_tables(s, port_a)

    # 2. Adapter-to-valuation deterministic cutoff tests across:
    #    - 2024-11-29: US Black Friday early close (18:00 UTC), LSE GMT (16:30 UTC), NSE (10:00 UTC)
    #    - 2025-01-15: US EST (21:00 UTC), LSE GMT (16:30 UTC), NSE (10:00 UTC)
    #    - 2025-07-01: US EDT (20:00 UTC), LSE BST (15:30 UTC), NSE (10:00 UTC)
    nse_dates = {
        date(2024, 11, 29): Decimal("1100.00"),
        date(2025, 1, 15): Decimal("1200.00"),
        date(2025, 7, 1): Decimal("1300.00"),
    }

    def _nse_handler(request: httpx.Request) -> httpx.Response:
        for d, px in nse_dates.items():
            if d.strftime("%Y%m%d") in request.url.path:
                csv_txt = (
                    "TradDt,TckrSymb,SctySrs,ISIN,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol\n"
                    f"{d.isoformat()},{nse_sym},BE,{nse_isin},{px - 50},{px},{px - 60},{px - 50},100\n"
                    f"{d.isoformat()},{nse_sym},EQ,{nse_isin},{px},{px + 10},{px - 10},{px},10000\n"
                )
                return httpx.Response(
                    200,
                    content=_make_zip_bytes(
                        f"BhavCopy_NSE_CM_0_0_0_{d.strftime('%Y%m%d')}_F_0000.csv", csv_txt
                    ),
                )
        return httpx.Response(404)

    nse_adapter = NseBhavcopyAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"nsearchives.nseindia.com"}),
            transport=httpx.MockTransport(_nse_handler),
            dns_resolver=_public_dns,
        ),
        now_provider=lambda: datetime(2025, 7, 2, 12, 0, tzinfo=timezone.utc),
    )

    for d_nse in nse_dates:
        r_n = await sync_svc.sync_prices(
            user_id=uid_a,
            adapter=nse_adapter,
            instrument_ids=[inst_nse],
            preferred_id_types=("nse_symbol", "isin"),
            from_date=d_nse,
            to_date=d_nse,
        )
        assert r_n.status == "COMPLETED"
        assert r_n.ingested_count == 1
        async with factory() as s_chk:
            assert await _snapshot_protected_tables(s_chk, port_a) == baseline

    # Sync Yahoo Finance bars for NSE (lower priority than Bhavcopy), BSE, US, and UK
    ts_list = [
        int(datetime(2024, 11, 29, 14, 30, tzinfo=timezone.utc).timestamp()),
        int(datetime(2025, 1, 15, 14, 30, tzinfo=timezone.utc).timestamp()),
        int(datetime(2025, 7, 1, 14, 30, tzinfo=timezone.utc).timestamp()),
    ]
    ts_in_list = [
        int(datetime(2024, 11, 29, 9, 0, tzinfo=timezone.utc).timestamp()),
        int(datetime(2025, 1, 15, 9, 0, tzinfo=timezone.utc).timestamp()),
        int(datetime(2025, 7, 1, 9, 0, tzinfo=timezone.utc).timestamp()),
    ]

    def _yf_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if us_ticker in path:
            return httpx.Response(
                200,
                json={
                    "chart": {
                        "result": [
                            {
                                "meta": {"exchangeName": "NMS", "currency": "USD"},
                                "timestamp": ts_list,
                                "indicators": {
                                    "quote": [
                                        {
                                            "open": [105.0, 115.0, 125.0],
                                            "high": [112.0, 122.0, 132.0],
                                            "low": [104.0, 114.0, 124.0],
                                            "close": [110.0, 120.0, 130.0],
                                            "volume": [1000, 1000, 1000],
                                        }
                                    ],
                                    "adjclose": [{"adjclose": [50.0, 55.0, 60.0]}],
                                },
                            }
                        ],
                        "error": None,
                    }
                },
            )
        if uk_ticker in path:
            return httpx.Response(
                200,
                json={
                    "chart": {
                        "result": [
                            {
                                "meta": {"exchangeName": "LSE", "currency": "GBp"},
                                "timestamp": ts_in_list,
                                "indicators": {
                                    "quote": [
                                        {
                                            "open": [2100, 2200, 2300],
                                            "high": [2150, 2250, 2450],
                                            "low": [2050, 2150, 2250],
                                            "close": [2100, 2200, 2400],
                                            "volume": [500, 500, 500],
                                        }
                                    ],
                                    "adjclose": [{"adjclose": [1000, 1000, 1000]}],
                                },
                            }
                        ],
                        "error": None,
                    }
                },
            )
        if bse_ticker in path:
            return httpx.Response(
                200,
                json={
                    "chart": {
                        "result": [
                            {
                                "meta": {"exchangeName": "BOM", "currency": "INR"},
                                "timestamp": ts_in_list,
                                "indicators": {
                                    "quote": [
                                        {
                                            "open": [510.0, 520.0, 540.0],
                                            "high": [520.0, 530.0, 560.0],
                                            "low": [505.0, 515.0, 535.0],
                                            "close": [515.0, 525.0, 550.0],
                                            "volume": [200, 200, 200],
                                        }
                                    ]
                                },
                            }
                        ],
                        "error": None,
                    }
                },
            )
        if nse_sym in path:
            return httpx.Response(
                200,
                json={
                    "chart": {
                        "result": [
                            {
                                "meta": {"exchangeName": "NSI", "currency": "INR"},
                                "timestamp": ts_in_list,
                                "indicators": {
                                    "quote": [
                                        {
                                            "open": [1090.0, 1190.0, 1290.0],
                                            "high": [1100.0, 1200.0, 1300.0],
                                            "low": [1080.0, 1180.0, 1280.0],
                                            "close": [1095.0, 1195.0, 1295.0],
                                            "volume": [300, 300, 300],
                                        }
                                    ]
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
        expected_currencies={
            inst_nse: "INR",
            inst_bse: "INR",
            inst_us: "USD",
            inst_uk: "GBP",
        },
        now_provider=lambda: datetime(2025, 7, 2, 12, 0, tzinfo=timezone.utc),
    )

    for d_req in (date(2024, 11, 29), date(2025, 1, 15), date(2025, 7, 1)):
        r_y = await sync_svc.sync_prices(
            user_id=uid_a,
            adapter=yf_adapter,
            instrument_ids=[inst_nse, inst_bse, inst_us, inst_uk],
            preferred_id_types=("yahoo_ticker",),
            from_date=d_req,
            to_date=d_req,
        )
        assert r_y.status == "COMPLETED"
        assert r_y.ingested_count == 4
        async with factory() as s_chk:
            assert await _snapshot_protected_tables(s_chk, port_a) == baseline

    # Amendment 1: After all successful syncs, all 6 protected snapshots must be 100% unchanged
    async with factory() as s:
        assert await _snapshot_protected_tables(s, port_a) == baseline

    # 3. Deterministic cutoff checks (cutoff - 1s vs cutoff) on NSE, US (early/EST/EDT), LSE (GMT/BST)
    async with factory() as s:
        val_svc = PortfolioValuationService(s)

        # NSE 10:00 UTC cutoff on 2025-07-01
        px_nse_pre = await val_svc._find_best_price(
            instrument_id=inst_nse,
            valuation_date=date(2025, 7, 1),
            as_of_ts=datetime(2025, 7, 1, 9, 59, 59, tzinfo=timezone.utc),
            max_lookback_days=7,
        )
        assert px_nse_pre is None  # no prior bar within 7 days
        px_nse_at = await val_svc._find_best_price(
            instrument_id=inst_nse,
            valuation_date=date(2025, 7, 1),
            as_of_ts=datetime(2025, 7, 1, 10, 0, 0, tzinfo=timezone.utc),
            max_lookback_days=7,
        )
        assert px_nse_at is not None
        assert px_nse_at.provider_code == "nse_bhavcopy"
        assert px_nse_at.close_price == Decimal("1300.000000")

        # US Black Friday early close 18:00 UTC (2024-11-29), EST 21:00 UTC (2025-01-15), EDT 20:00 UTC (2025-07-01)
        for d_chk, cutoff_utc, exp_px in [
            (date(2024, 11, 29), datetime(2024, 11, 29, 18, 0, 0, tzinfo=timezone.utc), Decimal("110.000000")),
            (date(2025, 1, 15), datetime(2025, 1, 15, 21, 0, 0, tzinfo=timezone.utc), Decimal("120.000000")),
            (date(2025, 7, 1), datetime(2025, 7, 1, 20, 0, 0, tzinfo=timezone.utc), Decimal("130.000000")),
        ]:
            assert (
                await val_svc._find_best_price(
                    instrument_id=inst_us,
                    valuation_date=d_chk,
                    as_of_ts=cutoff_utc - timedelta(seconds=1),
                    max_lookback_days=7,
                )
                is None
            )
            px_us = await val_svc._find_best_price(
                instrument_id=inst_us,
                valuation_date=d_chk,
                as_of_ts=cutoff_utc,
                max_lookback_days=7,
            )
            assert px_us is not None and px_us.close_price == exp_px

        # LSE GMT 16:30 UTC (2025-01-15) & BST 15:30 UTC (2025-07-01)
        for d_chk, cutoff_utc, exp_px in [
            (date(2025, 1, 15), datetime(2025, 1, 15, 16, 30, 0, tzinfo=timezone.utc), Decimal("22.000000")),
            (date(2025, 7, 1), datetime(2025, 7, 1, 15, 30, 0, tzinfo=timezone.utc), Decimal("24.000000")),
        ]:
            assert (
                await val_svc._find_best_price(
                    instrument_id=inst_uk,
                    valuation_date=d_chk,
                    as_of_ts=cutoff_utc - timedelta(seconds=1),
                    max_lookback_days=7,
                )
                is None
            )
            px_uk = await val_svc._find_best_price(
                instrument_id=inst_uk,
                valuation_date=d_chk,
                as_of_ts=cutoff_utc,
                max_lookback_days=7,
            )
            assert px_uk is not None and px_uk.close_price == exp_px

        # Adjusted-price exclusion & same-provider EOD_CLOSE > DELAYED precedence:
        # Add is_adjusted=True EOD row AND a later DELAYED quote on 2025-07-01 for inst_us;
        # valuation must still select the unadjusted EOD_CLOSE (130.00 USD).
        yf_prov = (
            await s.execute(select(DataProvider).where(DataProvider.code == "yfinance"))
        ).scalar_one()
        s.add_all(
            [
                PriceHistory(
                    instrument_id=inst_us,
                    provider_id=yf_prov.id,
                    price_timestamp=datetime(2025, 7, 1, 20, 0, tzinfo=timezone.utc),
                    price_date=date(2025, 7, 1),
                    interval="1D",
                    price_type="EOD_CLOSE",
                    is_adjusted=True,
                    close_price=Decimal("999.99"),
                    currency="USD",
                    fetched_at=datetime.now(timezone.utc),
                ),
                PriceHistory(
                    instrument_id=inst_us,
                    provider_id=yf_prov.id,
                    price_timestamp=datetime(2025, 7, 1, 21, 0, tzinfo=timezone.utc),
                    price_date=date(2025, 7, 1),
                    interval="1D",
                    price_type="DELAYED",
                    is_adjusted=False,
                    close_price=Decimal("888.88"),
                    currency="USD",
                    fetched_at=datetime.now(timezone.utc),
                ),
            ]
        )
        await s.commit()

        best_us = await val_svc._find_best_price(
            instrument_id=inst_us,
            valuation_date=date(2025, 7, 1),
            as_of_ts=datetime(2025, 7, 1, 22, 0, tzinfo=timezone.utc),
            max_lookback_days=7,
        )
        assert best_us is not None
        assert best_us.price_type == "EOD_CLOSE"
        assert best_us.is_adjusted is False
        assert best_us.close_price == Decimal("130.000000")

        # 4. Exact Decimal multi-currency valuation on 2025-07-01:
        #    - NSE: 10 * 1,300 INR = 13,000.000000 INR (nse_bhavcopy)
        #    - BSE: 20 * 550 INR   = 11,000.000000 INR (yfinance)
        #    - US:  10 * 130 USD * 85 INR/USD = 110,500.000000 INR (yfinance)
        #    - UK:  10 * 24 GBP * 105 INR/GBP = 25,200.000000 INR (yfinance, GBp 2400 -> GBP 24.00)
        #    - Valued holdings = 159,700.000000 INR
        #    - Cash = 80,000.000000 INR
        #    - Total portfolio = 239,700.000000 INR
        val_res = await val_svc.compute_valuation(
            user_id=uid_a,
            portfolio_id=port_a,
            valuation_date=date(2025, 7, 1),
        )
        await s.commit()

        assert val_res.completeness_status == "COMPLETE"
        assert val_res.valued_market_value == Decimal("159700.000000")
        assert val_res.cash_value == Decimal("80000.000000")
        assert val_res.total_market_value == Decimal("239700.000000")

        # Amendment 1: compute_valuation added 1 PortfolioValuation row; ledger/tax-lots remain untouched
        after_val_snap = await _snapshot_protected_tables(s, port_a)
        assert after_val_snap["txns"] == baseline["txns"]
        assert after_val_snap["entries"] == baseline["entries"]
        assert after_val_snap["snaps"] == baseline["snaps"]
        assert after_val_snap["lots"] == baseline["lots"]
        assert after_val_snap["disposals"] == baseline["disposals"]
        assert len(after_val_snap["vals"]) == 1
        assert after_val_snap["vals"][0][1] == date(2025, 7, 1)
        assert after_val_snap["vals"][0][2] == Decimal("239700.000000")

        # 7-day equity staleness boundary: +7 days (2025-07-08) still valued; +8 days (2025-07-09) missing
        v_7d = await val_svc.preview_holdings_valuation(
            user_id=uid_a,
            portfolio_id=port_a,
            valuation_date=date(2025, 7, 8),
            as_of_ts=datetime(2025, 7, 8, 23, 59, 59, tzinfo=timezone.utc),
            valuation_mode="daily_snapshot",
        )
        assert v_7d.valued_market_value == Decimal("159700.000000")

        v_8d = await val_svc.preview_holdings_valuation(
            user_id=uid_a,
            portfolio_id=port_a,
            valuation_date=date(2025, 7, 9),
            as_of_ts=datetime(2025, 7, 9, 23, 59, 59, tzinfo=timezone.utc),
            valuation_mode="daily_snapshot",
        )
        assert v_8d.completeness_status != "COMPLETE"
        assert v_8d.missing_price_count == 4

    # 5. Amendment 2: Explicit tenant isolation & cross-owner security audit
    async with factory() as s:
        # Owner B cannot preview or compute valuation on Owner A's portfolio
        with pytest.raises(NotFoundError):
            await PortfolioValuationService(s).preview_holdings_valuation(
                user_id=uid_b,
                portfolio_id=port_a,
                valuation_date=date(2025, 7, 1),
            )
        with pytest.raises(NotFoundError):
            await PortfolioValuationService(s).compute_valuation(
                user_id=uid_b,
                portfolio_id=port_a,
                valuation_date=date(2025, 7, 1),
            )
        assert await _snapshot_protected_tables(s, port_a) == after_val_snap

        mgmt = MarketDataProviderManagementService(s)
        # Owner B cannot see Owner A's sync runs
        runs_b, total_b = await mgmt.list_sync_runs(user_id=uid_b, limit=50, offset=0)
        assert runs_b == [] and total_b == 0

        # Owner A stores a BYOK credential (on auth-requiring provider 'fred'); Owner B cannot see or deactivate it
        await mgmt.rotate_user_credential(
            provider_code="fred",
            user_id=uid_a,
            api_key="secret-owner-a-key",
            keyring=keyring,
        )
        await s.commit()

        health_b = await mgmt.list_providers_health(user_id=uid_b, is_owner=True)
        fred_health_b = next(h for h in health_b if h.code == "fred")
        assert fred_health_b.user_credential_status == "none"
        with pytest.raises(NotFoundError):
            await mgmt.deactivate_user_credential(user_id=uid_b, provider_code="fred")

        # Owner B rotating their own credential does not overwrite or affect Owner A's credential
        await mgmt.rotate_user_credential(
            provider_code="fred",
            user_id=uid_b,
            api_key="secret-owner-b-key",
            keyring=keyring,
        )
        await s.commit()
        health_a = await mgmt.list_providers_health(user_id=uid_a, is_owner=True)
        fred_health_a = next(h for h in health_a if h.code == "fred")
        assert fred_health_a.user_credential_status == "valid"

    # 6. Provider failure isolation & fail-closed guards (no PriceHistory or ledger mutation)
    async with factory() as s:
        ph_count_before = (
            await s.execute(
                select(func.count(PriceHistory.id)).where(
                    PriceHistory.instrument_id.in_([inst_nse, inst_bse, inst_us, inst_uk])
                )
            )
        ).scalar_one()
        snap_before_failures = await _snapshot_protected_tables(s, port_a)

    # 6a. NSE SSRF blocked
    ssrf_nse = NseBhavcopyAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"nsearchives.nseindia.com"}),
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(302, headers={"Location": "https://evil.test"})
            ),
            dns_resolver=_public_dns,
        ),
        now_provider=lambda: datetime(2025, 7, 2, 12, 0, tzinfo=timezone.utc),
    )
    with pytest.raises(ProviderSsrfBlockedError) as exc_ssrf:
        await sync_svc.sync_prices(
            user_id=uid_a,
            adapter=ssrf_nse,
            instrument_ids=[inst_nse],
            preferred_id_types=("nse_symbol",),
            from_date=date(2025, 7, 1),
            to_date=date(2025, 7, 1),
        )
    async with factory() as s_chk:
        assert await _snapshot_protected_tables(s_chk, port_a) == snap_before_failures

    # 6b. Missing NSE archive on confirmed trading day (2025-07-01) -> ARCHIVE_MISSING_FOR_TRADING_DAY
    missing_nse = NseBhavcopyAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"nsearchives.nseindia.com"}),
            transport=httpx.MockTransport(lambda _r: httpx.Response(404)),
            dns_resolver=_public_dns,
        ),
        now_provider=lambda: datetime(2025, 7, 2, 12, 0, tzinfo=timezone.utc),
    )
    with pytest.raises(ProviderTransientError) as exc_nse_404:
        await sync_svc.sync_prices(
            user_id=uid_a,
            adapter=missing_nse,
            instrument_ids=[inst_nse],
            preferred_id_types=("nse_symbol",),
            from_date=date(2025, 7, 1),
            to_date=date(2025, 7, 1),
            fail_fast=False,
        )
    assert exc_nse_404.value.failure_category == "ARCHIVE_MISSING_FOR_TRADING_DAY"
    async with factory() as s_chk:
        assert await _snapshot_protected_tables(s_chk, port_a) == snap_before_failures

    # 6c. Uncovered NSE calendar date (2023-12-29, before 2024-01-01 coverage) fails closed with 0 HTTP calls
    uncovered_calls = 0

    def _uncovered_handler(_r: httpx.Request) -> httpx.Response:
        nonlocal uncovered_calls
        uncovered_calls += 1
        return httpx.Response(200)

    uncovered_nse = NseBhavcopyAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"nsearchives.nseindia.com"}),
            transport=httpx.MockTransport(_uncovered_handler),
            dns_resolver=_public_dns,
        ),
        now_provider=lambda: datetime(2025, 7, 2, 12, 0, tzinfo=timezone.utc),
    )
    with pytest.raises(ProviderDataValidationError) as exc_uncov:
        await sync_svc.sync_prices(
            user_id=uid_a,
            adapter=uncovered_nse,
            instrument_ids=[inst_nse],
            preferred_id_types=("nse_symbol",),
            from_date=date(2023, 12, 29),
            to_date=date(2023, 12, 29),
        )
    assert uncovered_calls == 0
    async with factory() as s_chk:
        assert await _snapshot_protected_tables(s_chk, port_a) == snap_before_failures

    # 6d. Yahoo fatal DNS error fails sync even with fail_fast=False
    dns_yf = YfinanceEquityAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"query1.finance.yahoo.com"}),
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
            dns_resolver=lambda _h, _p, **_: (_ for _ in ()).throw(socket.gaierror("DNS fail")),
        ),
    )
    with pytest.raises(ProviderTransientError) as exc_dns:
        await sync_svc.sync_prices(
            user_id=uid_a,
            adapter=dns_yf,
            instrument_ids=[inst_us],
            preferred_id_types=("yahoo_ticker",),
            from_date=date(2025, 7, 1),
            to_date=date(2025, 7, 1),
            fail_fast=False,
        )
    assert exc_dns.value.failure_category == "DNS_RESOLUTION_FAILED"
    async with factory() as s_chk:
        assert await _snapshot_protected_tables(s_chk, port_a) == snap_before_failures

    # 6e. Yahoo fatal TLS error fails sync even with fail_fast=False
    def _tls_fail(_r: httpx.Request) -> httpx.Response:
        try:
            raise ssl.SSLError("CERTIFICATE_VERIFY_FAILED")
        except ssl.SSLError as ssl_exc:
            raise httpx.ConnectError("TLS failure") from ssl_exc

    tls_yf = YfinanceEquityAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"query1.finance.yahoo.com"}),
            transport=httpx.MockTransport(_tls_fail),
            dns_resolver=_public_dns,
        ),
    )
    with pytest.raises(ProviderTransientError) as exc_tls:
        await sync_svc.sync_prices(
            user_id=uid_a,
            adapter=tls_yf,
            instrument_ids=[inst_us],
            preferred_id_types=("yahoo_ticker",),
            from_date=date(2025, 7, 1),
            to_date=date(2025, 7, 1),
            fail_fast=False,
        )
    assert exc_tls.value.failure_category == "TLS_HANDSHAKE_FAILED"
    async with factory() as s_chk:
        assert await _snapshot_protected_tables(s_chk, port_a) == snap_before_failures

    async with factory() as s:
        ph_count_after = (
            await s.execute(
                select(func.count(PriceHistory.id)).where(
                    PriceHistory.instrument_id.in_([inst_nse, inst_bse, inst_us, inst_uk])
                )
            )
        ).scalar_one()
        assert ph_count_after == ph_count_before

        for exc_obj, exp_cat in [
            (exc_ssrf.value, "SSRF_BLOCKED"),
            (exc_nse_404.value, "ARCHIVE_MISSING_FOR_TRADING_DAY"),
            (exc_uncov.value, "INVALID_PROVIDER_PAYLOAD"),
            (exc_dns.value, "DNS_RESOLUTION_FAILED"),
            (exc_tls.value, "TLS_HANDSHAKE_FAILED"),
        ]:
            run_row = await s.get(MarketDataSyncRun, getattr(exc_obj, "sync_run_id"))
            assert run_row is not None
            assert run_row.status == "FAILED"
            assert run_row.failure_category == exp_cat

        # All 6 protected snapshots (including existing PortfolioValuation row) unchanged after failures
        assert await _snapshot_protected_tables(s, port_a) == snap_before_failures
