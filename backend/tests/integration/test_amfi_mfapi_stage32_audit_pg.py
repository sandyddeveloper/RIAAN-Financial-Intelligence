"""Phase A3.2 Final Audit: PostgreSQL 18 integration, valuation freshness, failure isolation & ledger immutability."""

from __future__ import annotations

import socket
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.accounting.errors import InvalidFinancialValueError
from app.accounting.services.commands import JournalLegInput, PostTransactionCommand
from app.accounting.services.market_data_providers import (
    AmfiNavAdapter,
    KeyringSecretCipher,
    MarketDataSyncService,
    MfapiNavAdapter,
    ProviderResilienceCoordinator,
    ProviderSsrfBlockedError,
    SecureProviderHttpClient,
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

_IST = timezone(timedelta(hours=5, minutes=30), name="IST")


def _public_dns(host: str, port: int, **_: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


async def _seed_a32_context(db_engine: AsyncEngine) -> dict[str, Any]:
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        async with s.begin():
            uid = uuid4()
            s.add(
                User(
                    id=uid,
                    email=f"a32_{uid.hex[:8]}@example.com",
                    password_hash=hash_password("StrongPass123!"),
                    display_name="A3.2 Audit User",
                    role="owner",
                    is_active=True,
                )
            )
            await s.flush()

            portfolio = Portfolio(
                user_id=uid,
                name="A3.2 MF Audit Portfolio",
                base_currency="INR",
                is_default=True,
            )
            s.add(portfolio)
            await s.flush()

            account = Account(
                user_id=uid,
                portfolio_id=portfolio.id,
                account_type="demat_equity",
                institution_name="MFCentral",
                label="MF Folio Account",
                base_currency="INR",
            )
            s.add(account)
            await s.flush()

            mf_cat = (
                await s.execute(select(AssetCategory).where(AssetCategory.code == "IN_MF_EQUITY"))
            ).scalar_one_or_none()
            if mf_cat is None:
                mf_cat = AssetCategory(
                    code="IN_MF_EQUITY",
                    name="Indian Equity Mutual Fund",
                    asset_group="mutual_fund",
                    default_allows_fractional=True,
                    default_quantity_scale=4,
                    default_valuation_basis="nav_eod",
                    default_stale_hours=48,
                )
                s.add(mf_cat)
                await s.flush()

            suffix = str(uid.int % 9000 + 1000)
            code_a = f"11{suffix}"
            code_b = f"00{suffix}"  # leading zeros preserved
            isin_a = f"INF{suffix}K01A12"

            inst_a = FinancialInstrument(
                category_id=mf_cat.id,
                canonical_symbol=f"MF_A_{uid.hex[:6]}",
                name="Audit Equity MF A",
                exchange_code="AMFI",
                currency="INR",
                quantity_scale=4,
                allows_fractional=True,
                valuation_basis="nav_eod",
                allows_short=False,
            )
            inst_b = FinancialInstrument(
                category_id=mf_cat.id,
                canonical_symbol=f"MF_B_{uid.hex[:6]}",
                name="Audit Equity MF B",
                exchange_code="AMFI",
                currency="INR",
                quantity_scale=4,
                allows_fractional=True,
                valuation_basis="nav_eod",
                allows_short=False,
            )
            s.add_all([inst_a, inst_b])
            await s.flush()

            s.add_all(
                [
                    InstrumentIdentifier(
                        instrument_id=inst_a.id,
                        id_type="amfi_code",
                        id_value=code_a,
                        is_primary=True,
                    ),
                    InstrumentIdentifier(
                        instrument_id=inst_a.id,
                        id_type="isin",
                        id_value=isin_a,
                        is_primary=False,
                    ),
                    InstrumentIdentifier(
                        instrument_id=inst_b.id,
                        id_type="amfi_code",
                        id_value=code_b,
                        is_primary=True,
                    ),
                ]
            )

            # Ensure amfi_nav and mfapi start clean for this test
            await s.execute(
                update(DataProvider)
                .where(DataProvider.code.in_(["amfi_nav", "mfapi"]))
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
        "inst_a": inst_a.id,
        "inst_b": inst_b.id,
        "code_a": code_a,
        "code_b": code_b,
        "isin_a": isin_a,
    }


async def _ledger_snapshot(s: AsyncSession, portfolio_id: Any) -> dict[str, Any]:
    txns = list(
        (
            await s.execute(
                select(Transaction.id, Transaction.status, Transaction.net_amount)
                .where(Transaction.portfolio_id == portfolio_id)
                .order_by(Transaction.id)
            )
        ).all()
    )
    entries = (
        await s.execute(
            select(func.count(TransactionEntry.id))
            .join(Transaction, TransactionEntry.transaction_id == Transaction.id)
            .where(Transaction.portfolio_id == portfolio_id)
        )
    ).scalar_one()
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
    lots = (
        await s.execute(
            select(func.count(TaxLot.id)).where(TaxLot.portfolio_id == portfolio_id)
        )
    ).scalar_one()
    disposals = (
        await s.execute(
            select(func.count(TaxLotDisposal.id)).where(
                TaxLotDisposal.portfolio_id == portfolio_id
            )
        )
    ).scalar_one()
    vals = (
        await s.execute(
            select(func.count(PortfolioValuation.id)).where(
                PortfolioValuation.portfolio_id == portfolio_id
            )
        )
    ).scalar_one()
    return {
        "txns": [(r[0], r[1], r[2]) for r in txns],
        "entries": entries,
        "snaps": [(r[0], r[1], r[2]) for r in snaps],
        "lots": lots,
        "disposals": disposals,
        "vals": vals,
    }


async def test_a32_end_to_end_nav_valuation_freshness_isolation_and_ledger_immutability_pg(
    db_engine: AsyncEngine,
) -> None:
    ctx = await _seed_a32_context(db_engine)
    uid = ctx["user_id"]
    pid = ctx["portfolio_id"]
    aid = ctx["account_id"]
    inst_a = ctx["inst_a"]
    inst_b = ctx["inst_b"]
    code_a = ctx["code_a"]
    code_b = ctx["code_b"]
    isin_a = ctx["isin_a"]

    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    keyring = KeyringSecretCipher({1: Fernet.generate_key().decode("utf-8")}, primary_version=1)
    coord = ProviderResilienceCoordinator(factory, failure_threshold=10)
    sync_svc = MarketDataSyncService(factory, keyring=keyring, resilience=coord)

    today_ist = datetime.now(_IST).date()
    d_hist = today_ist - timedelta(days=5)
    d_latest = today_ist - timedelta(days=1)

    # 1. Post initial DEPOSIT + BUY transactions for Fund A (100 units @ 100) and Fund B (50 units @ 200)
    async with factory() as s:
        poster = PostingService(s)
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.DEPOSIT,
                trade_date=d_hist - timedelta(days=2),
                settlement_date=d_hist - timedelta(days=2),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime.combine(
                    d_hist - timedelta(days=2), time(9, 0), tzinfo=timezone.utc
                ),
                currency="INR",
                gross_amount=Decimal("25000.00"),
                net_amount=Decimal("25000.00"),
                is_external_cash_flow=True,
                source_type=SourceType.MANUAL,
                idempotency_key="a32-dep-1",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("25000.00"), "INR"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("25000.00"), "INR"),
                ),
            )
        )
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.BUY,
                trade_date=d_hist,
                settlement_date=d_hist,
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime.combine(d_hist, time(9, 30), tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("10000.00"),
                net_amount=Decimal("10000.00"),
                source_type=SourceType.MANUAL,
                idempotency_key="a32-buy-a",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("10000.00"),
                        "INR",
                        instrument_id=inst_a,
                        quantity=Decimal("100.0000"),
                        unit_price=Decimal("100.00"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("10000.00"), "INR"),
                ),
            )
        )
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.BUY,
                trade_date=d_hist,
                settlement_date=d_hist,
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime.combine(d_hist, time(9, 45), tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("10000.00"),
                net_amount=Decimal("10000.00"),
                source_type=SourceType.MANUAL,
                idempotency_key="a32-buy-b",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("10000.00"),
                        "INR",
                        instrument_id=inst_b,
                        quantity=Decimal("50.0000"),
                        unit_price=Decimal("200.00"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("10000.00"), "INR"),
                ),
            )
        )
        await s.commit()
        baseline_ledger = await _ledger_snapshot(s, pid)

    # 2. Ingest historical NAV via MFAPI (d_hist: A=110, B=210; d_latest: A=118, B=220)
    def _mfapi_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/{code_a}"):
            return httpx.Response(
                200,
                json={
                    "meta": {"scheme_code": code_a},
                    "status": "SUCCESS",
                    "data": [
                        {"date": d_hist.strftime("%d-%m-%Y"), "nav": "110.0000"},
                        {"date": d_latest.strftime("%d-%m-%Y"), "nav": "118.0000"},
                    ],
                },
            )
        if request.url.path.endswith(f"/{code_b}"):
            return httpx.Response(
                200,
                json={
                    "meta": {"scheme_code": code_b},
                    "status": "SUCCESS",
                    "data": [
                        {"date": d_hist.strftime("%d-%m-%Y"), "nav": "210.0000"},
                        {"date": d_latest.strftime("%d-%m-%Y"), "nav": "220.0000"},
                    ],
                },
            )
        return httpx.Response(404)

    mfapi_adapter = MfapiNavAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"api.mfapi.in"}),
            transport=httpx.MockTransport(_mfapi_handler),
            dns_resolver=_public_dns,
        ),
    )
    r_mfapi = await sync_svc.sync_prices(
        user_id=uid,
        adapter=mfapi_adapter,
        instrument_ids=[inst_a, inst_b],
        preferred_id_types=("amfi_code",),
        from_date=d_hist,
        to_date=d_latest,
    )
    assert r_mfapi.status == "COMPLETED"
    assert r_mfapi.ingested_count == 4

    # 3. Ingest latest NAV via AMFI (d_latest: A=120.50 overrides MFAPI's 118.00 in valuation priority)
    amfi_txt = (
        "Scheme Code;ISIN Div Payout/ISIN Growth;ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date\n"
        f"{code_a};{isin_a};-;Audit Equity MF A;120.5000;{d_latest.strftime('%d-%b-%Y')}\n"
    )
    amfi_adapter = AmfiNavAdapter(
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"www.amfiindia.com"}),
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, text=amfi_txt)),
            dns_resolver=_public_dns,
        )
    )
    r_amfi = await sync_svc.sync_prices(
        user_id=uid,
        adapter=amfi_adapter,
        instrument_ids=[inst_a],
        preferred_id_types=("amfi_code", "isin"),
        from_date=d_latest,
        to_date=d_latest,
    )
    assert r_amfi.status == "COMPLETED"
    assert r_amfi.ingested_count == 1

    # Verify ledger was NOT mutated by any ingestion
    async with factory() as s:
        assert await _ledger_snapshot(s, pid) == baseline_ledger

    # 4. Run PortfolioValuationService on d_latest:
    #    - Fund A uses AMFI 120.50 (priority 100 > MFAPI 80) -> 100 * 120.50 = 12,050.00
    #    - Fund B uses MFAPI 220.00 -> 50 * 220.00 = 11,000.00
    #    - Cash remaining = 25,000 - 10,000 - 10,000 = 5,000.00
    #    - Total portfolio value = 28,050.00
    async with factory() as s:
        val_svc = PortfolioValuationService(s)
        val_latest = await val_svc.compute_valuation(
            user_id=uid,
            portfolio_id=pid,
            valuation_date=d_latest,
        )
        await s.commit()

        assert val_latest.total_market_value == Decimal("28050.000000")
        assert val_latest.valued_market_value == Decimal("23050.000000")
        assert val_latest.cash_value == Decimal("5000.000000")
        assert val_latest.unrealized_pnl == Decimal("3050.000000")
        assert val_latest.completeness_status == "COMPLETE"

        by_inst = {h.instrument_id: h for h in val_latest.holdings}
        assert by_inst[inst_a].price_source == "amfi_nav"
        assert by_inst[inst_a].market_value_base == Decimal("12050.000000")
        assert by_inst[inst_b].price_source == "mfapi"
        assert by_inst[inst_b].market_value_base == Decimal("11000.000000")

        # 5. Historical valuation on d_hist uses MFAPI d_hist prices (110 & 210)
        val_hist = await val_svc.preview_holdings_valuation(
            user_id=uid,
            portfolio_id=pid,
            valuation_date=d_hist,
            as_of_ts=datetime.combine(d_hist, time(23, 59, 59), tzinfo=timezone.utc),
            valuation_mode="historical_reconstruction",
        )
        assert val_hist.total_market_value == Decimal("26500.000000")  # 11000 + 10500 + 5000

        # 6. Valuation freshness: 15:30 IST = 10:00 UTC boundary check
        #    At 09:59:59 UTC on d_latest, d_latest NAV (10:00 UTC) is NOT yet published,
        #    so valuation falls back to d_hist NAVs (110 & 210 -> 26,500).
        val_pre_close = await val_svc.preview_holdings_valuation(
            user_id=uid,
            portfolio_id=pid,
            valuation_date=d_latest,
            as_of_ts=datetime.combine(d_latest, time(9, 59, 59), tzinfo=timezone.utc),
            valuation_mode="live",
        )
        assert val_pre_close.total_market_value == Decimal("26500.000000")

        #    At 10:00:00 UTC on d_latest, d_latest NAV IS published -> 28,050.
        val_at_close = await val_svc.preview_holdings_valuation(
            user_id=uid,
            portfolio_id=pid,
            valuation_date=d_latest,
            as_of_ts=datetime.combine(d_latest, time(10, 0, 0), tzinfo=timezone.utc),
            valuation_mode="live",
        )
        assert val_at_close.total_market_value == Decimal("28050.000000")

        # 7. Mutual-fund 10-day lookback staleness boundary:
        #    d_latest + 10 days -> still within 10-day lookback (valued_market_value == 23,050)
        #    d_latest + 11 days -> exceeds 10-day lookback -> price missing (missing_price_count == 2)
        d_edge_ok = d_latest + timedelta(days=10)
        val_edge_ok = await val_svc.preview_holdings_valuation(
            user_id=uid,
            portfolio_id=pid,
            valuation_date=d_edge_ok,
            as_of_ts=datetime.combine(d_edge_ok, time(23, 59, 59), tzinfo=timezone.utc),
            valuation_mode="daily_snapshot",
        )
        assert val_edge_ok.valued_market_value == Decimal("23050.000000")

        d_edge_expired = d_latest + timedelta(days=11)
        val_edge_expired = await val_svc.preview_holdings_valuation(
            user_id=uid,
            portfolio_id=pid,
            valuation_date=d_edge_expired,
            as_of_ts=datetime.combine(d_edge_expired, time(23, 59, 59), tzinfo=timezone.utc),
            valuation_mode="daily_snapshot",
        )
        assert val_edge_expired.completeness_status != "COMPLETE"
        assert val_edge_expired.missing_price_count == 2
        assert all(h.market_value_base is None for h in val_edge_expired.holdings)

    # 8. Provider failure isolation & failed-sync ledger immutability:
    #    Trigger SSRF failure on AMFI; verify AMFI circuit/failure is isolated from MFAPI,
    #    PriceHistory count is unchanged, and ledger remains untouched.
    async with factory() as s:
        ph_count_before = (
            await s.execute(
                select(func.count(PriceHistory.id)).where(
                    PriceHistory.instrument_id.in_([inst_a, inst_b])
                )
            )
        ).scalar_one()

    failing_amfi = AmfiNavAdapter(
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"www.amfiindia.com"}),
            transport=httpx.MockTransport(lambda _r: httpx.Response(302, headers={"Location": "https://evil.test"})),
            dns_resolver=_public_dns,
        )
    )
    with pytest.raises(ProviderSsrfBlockedError) as exc_ssrf:
        await sync_svc.sync_prices(
            user_id=uid,
            adapter=failing_amfi,
            instrument_ids=[inst_a],
            preferred_id_types=("amfi_code",),
            from_date=d_latest,
            to_date=d_latest,
        )

    # AMFI historical backfill rejection also persists FAILED run without mutating data or making outbound HTTP calls
    backfill_http_calls = 0

    def _tracked_amfi_handler(_r: httpx.Request) -> httpx.Response:
        nonlocal backfill_http_calls
        backfill_http_calls += 1
        return httpx.Response(200, text=amfi_txt)

    tracked_amfi = AmfiNavAdapter(
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"www.amfiindia.com"}),
            transport=httpx.MockTransport(_tracked_amfi_handler),
            dns_resolver=_public_dns,
        )
    )
    with pytest.raises(InvalidFinancialValueError) as exc_backfill:
        await sync_svc.sync_prices(
            user_id=uid,
            adapter=tracked_amfi,
            instrument_ids=[inst_a],
            preferred_id_types=("amfi_code",),
            from_date=d_latest - timedelta(days=1),
            to_date=d_latest,
        )
    assert backfill_http_calls == 0
    backfill_run_id = getattr(exc_backfill.value, "sync_run_id", None)
    assert backfill_run_id is not None

    # MFAPI remains completely operational despite AMFI failure
    r_mfapi_after = await sync_svc.sync_prices(
        user_id=uid,
        adapter=mfapi_adapter,
        instrument_ids=[inst_b],
        preferred_id_types=("amfi_code",),
        from_date=d_latest,
        to_date=d_latest,
    )
    assert r_mfapi_after.status == "COMPLETED"
    assert r_mfapi_after.skipped_count == 1  # idempotent duplicate skipped

    async with factory() as s:
        ph_count_after = (
            await s.execute(
                select(func.count(PriceHistory.id)).where(
                    PriceHistory.instrument_id.in_([inst_a, inst_b])
                )
            )
        ).scalar_one()
        assert ph_count_after == ph_count_before

        ssrf_run = await s.get(MarketDataSyncRun, getattr(exc_ssrf.value, "sync_run_id"))
        assert ssrf_run is not None
        assert ssrf_run.status == "FAILED"
        assert ssrf_run.failure_category == "SSRF_BLOCKED"

        backfill_run = await s.get(MarketDataSyncRun, backfill_run_id)
        assert backfill_run is not None
        assert backfill_run.status == "FAILED"
        assert backfill_run.failure_category == "UNSUPPORTED_HISTORICAL_BACKFILL"

        # Ledger & persisted valuation remain 100% immutable across all subsequent syncs/failures
        after_all = await _ledger_snapshot(s, pid)
        assert after_all["txns"] == baseline_ledger["txns"]
        assert after_all["entries"] == baseline_ledger["entries"]
        assert after_all["snaps"] == baseline_ledger["snaps"]
        assert after_all["lots"] == baseline_ledger["lots"]
        assert after_all["disposals"] == baseline_ledger["disposals"]
        assert after_all["vals"] == 1  # only the explicit compute_valuation() call
