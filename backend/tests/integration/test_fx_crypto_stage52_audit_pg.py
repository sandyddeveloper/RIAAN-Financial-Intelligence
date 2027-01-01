"""Phase A5.2 Final Audit: RBI/FRED FX, Crypto finality, staleness, tenant isolation & full-row immutability."""

from __future__ import annotations

import logging
import socket
import ssl
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from app.accounting.services.commands import JournalLegInput, PostTransactionCommand
from app.accounting.services.market_data_providers import (
    CcxtPublicCryptoAdapter,
    FredFxAdapter,
    KeyringSecretCipher,
    MarketDataProviderManagementService,
    MarketDataSyncService,
    ProviderAuthError,
    ProviderDataValidationError,
    ProviderResilienceCoordinator,
    ProviderSsrfBlockedError,
    ProviderTransientError,
    RbiDbieFxAdapter,
    SecureProviderHttpClient,
)
from app.accounting.services.posting_service import PostingService
from app.accounting.services.valuation_calc import resolve_fx_rate
from app.accounting.services.valuation_service import PortfolioValuationService
from app.accounting.types import SettlementStatus, SourceType, TxnType
from app.core.exceptions import NotFoundError
from app.core.logging import RedactingJsonFormatter
from app.core.security import hash_password
from app.db.models.accounting import (
    Account,
    AssetCategory,
    CurrencyExchangeRate,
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
from app.db.models.audit import AuditEvent
from app.db.models.connections import DataProvider, ProviderInstrumentMapping
from app.db.models.user import User
from cryptography.fernet import Fernet
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


def _public_dns(host: str, port: int, **_: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def _full_row_tuple(row: Any) -> tuple[tuple[str, str], ...]:
    return tuple((col.name, repr(getattr(row, col.name))) for col in row.__table__.columns)


async def _market_data_snapshot(s: AsyncSession) -> dict[str, Any]:
    prices = [
        _full_row_tuple(r)
        for r in (await s.execute(select(PriceHistory).order_by(PriceHistory.id))).scalars().all()
    ]
    fx = [
        _full_row_tuple(r)
        for r in (
            await s.execute(select(CurrencyExchangeRate).order_by(CurrencyExchangeRate.id))
        )
        .scalars()
        .all()
    ]
    return {"counts": (len(prices), len(fx)), "prices": prices, "fx": fx}


async def _protected_snapshot(s: AsyncSession, portfolio_id: UUID) -> dict[str, Any]:
    txns = [
        _full_row_tuple(r)
        for r in (
            await s.execute(
                select(Transaction)
                .where(Transaction.portfolio_id == portfolio_id)
                .order_by(Transaction.id)
            )
        )
        .scalars()
        .all()
    ]
    txn_ids = [r.id for r in (await s.execute(select(Transaction).where(Transaction.portfolio_id == portfolio_id))).scalars().all()]
    entries = (
        [
            _full_row_tuple(r)
            for r in (
                await s.execute(
                    select(TransactionEntry)
                    .where(TransactionEntry.transaction_id.in_(txn_ids))
                    .order_by(TransactionEntry.id)
                )
            )
            .scalars()
            .all()
        ]
        if txn_ids
        else []
    )
    snaps = [
        _full_row_tuple(r)
        for r in (
            await s.execute(
                select(PositionSnapshot)
                .where(PositionSnapshot.portfolio_id == portfolio_id)
                .order_by(PositionSnapshot.id)
            )
        )
        .scalars()
        .all()
    ]
    lots = [
        _full_row_tuple(r)
        for r in (
            await s.execute(
                select(TaxLot)
                .where(TaxLot.portfolio_id == portfolio_id)
                .order_by(TaxLot.id)
            )
        )
        .scalars()
        .all()
    ]
    disposals = [
        _full_row_tuple(r)
        for r in (
            await s.execute(
                select(TaxLotDisposal)
                .where(TaxLotDisposal.portfolio_id == portfolio_id)
                .order_by(TaxLotDisposal.id)
            )
        )
        .scalars()
        .all()
    ]
    vals = [
        _full_row_tuple(r)
        for r in (
            await s.execute(
                select(PortfolioValuation)
                .where(PortfolioValuation.portfolio_id == portfolio_id)
                .order_by(PortfolioValuation.id)
            )
        )
        .scalars()
        .all()
    ]
    return {
        "counts": (len(txns), len(entries), len(snaps), len(lots), len(disposals), len(vals)),
        "txns": txns,
        "entries": entries,
        "snaps": snaps,
        "lots": lots,
        "disposals": disposals,
        "vals": vals,
    }


async def _seed_a52_context(db_engine: AsyncEngine) -> dict[str, Any]:
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        async with s.begin():
            uid_a = uuid4()
            uid_b = uuid4()
            s.add_all(
                [
                    User(
                        id=uid_a,
                        email=f"a52_owner_a_{uid_a.hex[:8]}@example.com",
                        password_hash=hash_password("StrongPass123!"),
                        display_name="A5.2 Owner A",
                        role="owner",
                        is_active=True,
                    ),
                    User(
                        id=uid_b,
                        email=f"a52_owner_b_{uid_b.hex[:8]}@example.com",
                        password_hash=hash_password("StrongPass123!"),
                        display_name="A5.2 Owner B",
                        role="owner",
                        is_active=True,
                    ),
                ]
            )
            await s.flush()

            port_a = Portfolio(
                user_id=uid_a,
                name="A5.2 Crypto & FX Portfolio A",
                base_currency="INR",
                is_default=True,
            )
            port_b = Portfolio(
                user_id=uid_b,
                name="A5.2 Portfolio B",
                base_currency="INR",
                is_default=True,
            )
            s.add_all([port_a, port_b])
            await s.flush()

            acc_a = Account(
                user_id=uid_a,
                portfolio_id=port_a.id,
                account_type="crypto_exchange",
                institution_name="Binance",
                label="Crypto Spot Wallet",
                base_currency="INR",
            )
            s.add(acc_a)
            await s.flush()

            crypto_cat = (
                await s.execute(
                    select(AssetCategory).where(AssetCategory.asset_group == "crypto").limit(1)
                )
            ).scalar_one()

            tag = uid_a.hex[:6].upper()
            inst_btc = FinancialInstrument(
                category_id=crypto_cat.id,
                canonical_symbol=f"BTC52_{tag}",
                name="Bitcoin A5.2",
                exchange_code="BINANCE",
                currency="USD",
                quantity_scale=8,
                allows_fractional=True,
                valuation_basis="market_close",
                allows_short=False,
            )
            inst_eth = FinancialInstrument(
                category_id=crypto_cat.id,
                canonical_symbol=f"ETH52_{tag}",
                name="Ethereum A5.2",
                exchange_code="BINANCE",
                currency="USD",
                quantity_scale=8,
                allows_fractional=True,
                valuation_basis="market_close",
                allows_short=False,
            )
            s.add_all([inst_btc, inst_eth])
            await s.flush()

            ccxt_prov = (
                await s.execute(select(DataProvider).where(DataProvider.code == "ccxt_public"))
            ).scalar_one()
            rbi_prov = (
                await s.execute(select(DataProvider).where(DataProvider.code == "rbi_dbie"))
            ).scalar_one()
            fred_prov = (
                await s.execute(select(DataProvider).where(DataProvider.code == "fred"))
            ).scalar_one()

            await s.execute(
                delete(ProviderInstrumentMapping).where(
                    ProviderInstrumentMapping.provider_id == ccxt_prov.id,
                    ProviderInstrumentMapping.provider_symbol == "BTCUSDT",
                    ProviderInstrumentMapping.effective_from == date(2025, 1, 1),
                )
            )
            s.add_all(
                [
                    ProviderInstrumentMapping(
                        provider_id=ccxt_prov.id,
                        instrument_id=inst_btc.id,
                        provider_symbol="BTCUSDT",
                        effective_from=date(2025, 1, 1),
                        is_active=True,
                    ),
                    InstrumentIdentifier(
                        instrument_id=inst_eth.id,
                        id_type="coingecko_id",
                        id_value="ethereum",
                        is_primary=True,
                    ),
                ]
            )

            # Clean any prior FX rows on our isolated test dates so RBI > FRED priority is deterministic
            await s.execute(
                delete(CurrencyExchangeRate).where(
                    CurrencyExchangeRate.rate_date.in_(
                        [date(2025, 1, 3), date(2025, 1, 6), date(2025, 7, 3), date(2025, 7, 15)]
                    ),
                    CurrencyExchangeRate.provider_id.in_([rbi_prov.id, fred_prov.id]),
                )
            )
            await s.execute(
                update(DataProvider)
                .where(DataProvider.code.in_(["rbi_dbie", "fred", "ccxt_public"]))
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
        "inst_btc": inst_btc.id,
        "inst_eth": inst_eth.id,
        "rbi_id": rbi_prov.id,
        "fred_id": fred_prov.id,
        "ccxt_id": ccxt_prov.id,
    }


async def test_a52_fx_crypto_valuation_cutoffs_staleness_isolation_and_immutability_pg(
    db_engine: AsyncEngine,
) -> None:
    ctx = await _seed_a52_context(db_engine)
    uid_a: UUID = ctx["uid_a"]
    uid_b: UUID = ctx["uid_b"]
    port_a: UUID = ctx["port_a"]
    acc_a: UUID = ctx["acc_a"]
    inst_btc: UUID = ctx["inst_btc"]
    inst_eth: UUID = ctx["inst_eth"]

    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    keyring = KeyringSecretCipher({1: Fernet.generate_key().decode("utf-8")}, primary_version=1)
    coord = ProviderResilienceCoordinator(factory, failure_threshold=20)
    sync_svc = MarketDataSyncService(factory, keyring=keyring, resilience=coord)

    # 1. Post deposits & BUY transactions for BTC (0.5 BTC @ 100,000 USD) and ETH (2.0 ETH @ 2,500 USD)
    #    Deposits: 100,000 INR (fx=1) + 55,000 USD (fx=80) -> after buying 50,000 + 5,000 = 55,000 USD,
    #    remaining cash is 100,000.00 INR and 0.00 USD.
    d_buy = date(2025, 1, 2)
    async with factory() as s:
        poster = PostingService(s)
        for dep_key, dep_amt, dep_ccy, dep_fx in [
            ("a52-dep-inr", Decimal("100000.00"), "INR", Decimal("1")),
            ("a52-dep-usd", Decimal("55000.00"), "USD", Decimal("80")),
        ]:
            await poster.post_transaction(
                PostTransactionCommand(
                    user_id=uid_a,
                    portfolio_id=port_a,
                    account_id=acc_a,
                    txn_type=TxnType.DEPOSIT,
                    trade_date=date(2025, 1, 1),
                    settlement_date=date(2025, 1, 1),
                    settlement_status=SettlementStatus.CONFIRMED,
                    effective_at=datetime(2025, 1, 1, 9, 0, tzinfo=timezone.utc),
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
        for key, iid, qty, px in [
            ("a52-buy-btc", inst_btc, Decimal("0.50000000"), Decimal("100000.00")),
            ("a52-buy-eth", inst_eth, Decimal("2.00000000"), Decimal("2500.00")),
        ]:
            amt = qty * px
            await poster.post_transaction(
                PostTransactionCommand(
                    user_id=uid_a,
                    portfolio_id=port_a,
                    account_id=acc_a,
                    txn_type=TxnType.BUY,
                    trade_date=d_buy,
                    settlement_date=d_buy,
                    settlement_status=SettlementStatus.CONFIRMED,
                    effective_at=datetime(2025, 1, 2, 10, 0, tzinfo=timezone.utc),
                    currency="USD",
                    fx_rate_to_base=Decimal("80"),
                    gross_amount=amt,
                    net_amount=amt,
                    source_type=SourceType.MANUAL,
                    idempotency_key=key,
                    legs=(
                        JournalLegInput(
                            "ASSET_POSITION",
                            "DEBIT",
                            amt,
                            "USD",
                            instrument_id=iid,
                            quantity=qty,
                            unit_price=px,
                        ),
                        JournalLegInput("CASH", "CREDIT", amt, "USD"),
                    ),
                )
            )
        await s.commit()
        baseline_snap = await _protected_snapshot(s, port_a)

    # 2. RBI/FBIL FX sync across both sides of 2025-01-06 time shift (08:00 UTC vs 07:30 UTC) + 2025-07-03:
    #    Includes JPY/INR (per-100 JPY -> / 100) and USD/INR.
    fbil_rows_by_date = {
        date(2025, 1, 3): [
            {"processRunDate": "03-01-2025", "currencyPair": "USD / INR", "rate": "85.0000"},
            {"processRunDate": "03-01-2025", "currencyPair": "100 JPY / INR", "rate": "55.0000"},
        ],
        date(2025, 1, 6): [
            {"processRunDate": "06-01-2025", "currencyPair": "USD / INR", "rate": "86.0000"},
            {"processRunDate": "06-01-2025", "currencyPair": "100 JPY / INR", "rate": "56.0000"},
        ],
        date(2025, 7, 3): [
            {"processRunDate": "03-07-2025", "currencyPair": "USD / INR", "rate": "85.5000"},
            {"processRunDate": "03-07-2025", "currencyPair": "100 JPY / INR", "rate": "58.0000"},
        ],
    }

    def _fbil_handler(request: httpx.Request) -> httpx.Response:
        from_str = request.url.params.get("fromDate", "")
        dt = datetime.strptime(from_str, "%d-%m-%Y").date()
        return httpx.Response(200, json=fbil_rows_by_date.get(dt, []))

    rbi_adapter = RbiDbieFxAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"www.fbil.org.in"}),
            transport=httpx.MockTransport(_fbil_handler),
            dns_resolver=_public_dns,
        ),
    )
    for d_fx in (date(2025, 1, 3), date(2025, 1, 6), date(2025, 7, 3)):
        r_rbi = await sync_svc.sync_fx_rates(
            user_id=uid_a,
            adapter=rbi_adapter,
            fx_pairs=[("USD", "INR"), ("JPY", "INR")],
            from_date=d_fx,
            to_date=d_fx,
        )
        assert r_rbi.status == "COMPLETED"
        assert r_rbi.ingested_count == 2
        async with factory() as s:
            assert await _protected_snapshot(s, port_a) == baseline_snap

    # 3. FRED FX sync (USD/INR, EUR/USD, GBP/USD, USD/JPY) with BYOK key + "." unavailable observation
    fred_secret = "A52_FRED_BYOK_KEY_SECRET"
    async with factory() as s:
        await MarketDataProviderManagementService(s).rotate_user_credential(
            provider_code="fred",
            user_id=uid_a,
            api_key=fred_secret,
            keyring=keyring,
        )
        await s.commit()

    def _fred_handler(request: httpx.Request) -> httpx.Response:
        assert f"api_key={fred_secret}" in str(request.url)
        sid = request.url.params.get("series_id")
        if sid == "DEXINUS":
            return httpx.Response(
                200,
                json={
                    "observations": [
                        {"date": "2025-01-03", "value": "84.9000"},
                        {"date": "2025-07-03", "value": "85.2000"},
                        {"date": "2025-07-04", "value": "."},
                    ]
                },
            )
        if sid == "DEXUSEU":
            return httpx.Response(
                200, json={"observations": [{"date": "2025-07-03", "value": "1.0800"}]}
            )
        if sid == "DEXUSUK":
            return httpx.Response(
                200, json={"observations": [{"date": "2025-07-03", "value": "1.2700"}]}
            )
        return httpx.Response(
            200, json={"observations": [{"date": "2025-07-03", "value": "148.0000"}]}
        )

    fred_adapter = FredFxAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"api.stlouisfed.org"}),
            transport=httpx.MockTransport(_fred_handler),
            dns_resolver=_public_dns,
        ),
    )
    r_fred = await sync_svc.sync_fx_rates(
        user_id=uid_a,
        adapter=fred_adapter,
        fx_pairs=[("USD", "INR"), ("EUR", "USD"), ("GBP", "USD"), ("USD", "JPY")],
        from_date=date(2025, 7, 3),
        to_date=date(2025, 7, 4),
    )
    assert r_fred.status == "COMPLETED"
    assert r_fred.ingested_count == 4
    async with factory() as s:
        assert await _protected_snapshot(s, port_a) == baseline_snap

    # 4. Crypto sync with explicit allow_usdt_as_usd=True vs default False + unfinished candle vs EOD_CLOSE
    d_crypto = date(2025, 7, 3)
    open_ms = int(datetime(2025, 7, 3, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    close_ms = int(datetime(2025, 7, 3, 23, 59, 59, 999000, tzinfo=timezone.utc).timestamp() * 1000)

    def _crypto_handler(request: httpx.Request) -> httpx.Response:
        sym = request.url.params.get("symbol")
        if sym == "BTCUSDT":
            return httpx.Response(
                200,
                json=[[open_ms, "108000", "112000", "107000", "110000.00", "100", close_ms]],
            )
        if sym == "ETHUSDT":
            return httpx.Response(
                200,
                json=[[open_ms, "2900", "3100", "2850", "3000.00", "500", close_ms]],
            )
        return httpx.Response(404)

    # 4a. Default allow_usdt_as_usd=False rejects BTCUSDT/ETHUSDT for USD instruments
    crypto_default = CcxtPublicCryptoAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"data-api.binance.vision"}),
            transport=httpx.MockTransport(_crypto_handler),
            dns_resolver=_public_dns,
        ),
        expected_currencies={inst_btc: "USD", inst_eth: "USD"},
        now_provider=lambda: datetime(2025, 7, 4, 0, 0, 0, tzinfo=timezone.utc),
    )
    r_c_def = await sync_svc.sync_prices(
        user_id=uid_a,
        adapter=crypto_default,
        instrument_ids=[inst_btc, inst_eth],
        preferred_id_types=("coingecko_id",),
        from_date=d_crypto,
        to_date=d_crypto,
    )
    assert r_c_def.status == "FAILED"
    assert r_c_def.error_count == 2
    async with factory() as s:
        assert await _protected_snapshot(s, port_a) == baseline_snap

    # 4b. Unfinished candle (at close_ms, allow_delayed=True) -> DELAYED
    crypto_delayed = CcxtPublicCryptoAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"data-api.binance.vision"}),
            transport=httpx.MockTransport(_crypto_handler),
            dns_resolver=_public_dns,
        ),
        expected_currencies={inst_btc: "USD", inst_eth: "USD"},
        allow_usdt_as_usd=True,
        allow_delayed=True,
        now_provider=lambda: datetime.fromtimestamp(close_ms / 1000.0, tz=timezone.utc),
    )
    r_c_del = await sync_svc.sync_prices(
        user_id=uid_a,
        adapter=crypto_delayed,
        instrument_ids=[inst_btc, inst_eth],
        preferred_id_types=("coingecko_id",),
        from_date=d_crypto,
        to_date=d_crypto,
    )
    assert r_c_del.status == "COMPLETED"
    assert r_c_del.ingested_count == 2
    async with factory() as s:
        assert await _protected_snapshot(s, port_a) == baseline_snap
        delayed_rows = list(
            (
                await s.execute(
                    select(PriceHistory).where(
                        PriceHistory.instrument_id.in_([inst_btc, inst_eth]),
                        PriceHistory.price_date == d_crypto,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(delayed_rows) == 2
        assert all(r.price_type == "DELAYED" for r in delayed_rows)

    # 4c. Completed candle (strictly after close_ms, 2025-07-04 00:00:00Z) -> EOD_CLOSE
    crypto_eod = CcxtPublicCryptoAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"data-api.binance.vision"}),
            transport=httpx.MockTransport(_crypto_handler),
            dns_resolver=_public_dns,
        ),
        expected_currencies={inst_btc: "USD", inst_eth: "USD"},
        allow_usdt_as_usd=True,
        allow_delayed=False,
        now_provider=lambda: datetime(2025, 7, 4, 0, 0, 0, tzinfo=timezone.utc),
    )
    r_c_eod = await sync_svc.sync_prices(
        user_id=uid_a,
        adapter=crypto_eod,
        instrument_ids=[inst_btc, inst_eth],
        preferred_id_types=("coingecko_id",),
        from_date=d_crypto,
        to_date=d_crypto,
    )
    assert r_c_eod.status == "COMPLETED"
    assert r_c_eod.ingested_count == 2
    async with factory() as s:
        assert await _protected_snapshot(s, port_a) == baseline_snap

    # 5. Historical cutoffs, future FX exclusion, RBI > FRED priority, JPY scaling & exact valuation
    async with factory() as s:
        val_svc = PortfolioValuationService(s)

        # FBIL cutoff: 2025-01-03 is 08:00 UTC; 2025-01-06 is 07:30 UTC
        assert (
            await val_svc._find_best_fx_row(
                base_currency="USD",
                quote_currency="INR",
                valuation_date=date(2025, 1, 3),
                as_of_ts=datetime(2025, 1, 3, 7, 59, 59, tzinfo=timezone.utc),
            )
            is None
        )
        fx_0103 = await val_svc._find_best_fx_row(
            base_currency="USD",
            quote_currency="INR",
            valuation_date=date(2025, 1, 3),
            as_of_ts=datetime(2025, 1, 3, 8, 0, 0, tzinfo=timezone.utc),
        )
        assert fx_0103 is not None and fx_0103.rate == Decimal("85.0000000000")

        # On 2025-01-06 at 07:29:59 UTC, 2025-01-06 FBIL (07:30 UTC) is NOT yet available -> falls back to 2025-01-03 (85.00)
        fx_0106_pre = await val_svc._find_best_fx_row(
            base_currency="USD",
            quote_currency="INR",
            valuation_date=date(2025, 1, 6),
            as_of_ts=datetime(2025, 1, 6, 7, 29, 59, tzinfo=timezone.utc),
        )
        assert fx_0106_pre is not None and fx_0106_pre.rate == Decimal("85.0000000000")

        fx_0106_at = await val_svc._find_best_fx_row(
            base_currency="USD",
            quote_currency="INR",
            valuation_date=date(2025, 1, 6),
            as_of_ts=datetime(2025, 1, 6, 7, 30, 0, tzinfo=timezone.utc),
        )
        assert fx_0106_at is not None and fx_0106_at.rate == Decimal("86.0000000000")

        # FRED 23:59:59 UTC cutoff on EUR/USD (2025-07-03) + no future FX used
        assert (
            await val_svc._find_best_fx_row(
                base_currency="EUR",
                quote_currency="USD",
                valuation_date=date(2025, 7, 3),
                as_of_ts=datetime(2025, 7, 3, 23, 59, 58, tzinfo=timezone.utc),
            )
            is None
        )
        fx_eur = await val_svc._find_best_fx_row(
            base_currency="EUR",
            quote_currency="USD",
            valuation_date=date(2025, 7, 3),
            as_of_ts=datetime(2025, 7, 3, 23, 59, 59, tzinfo=timezone.utc),
        )
        assert fx_eur is not None and fx_eur.rate == Decimal("1.0800000000")

        # Direct JPY/INR (0.58) & inverse USD/JPY -> JPY/USD
        fx_jpy = await val_svc._find_best_fx_row(
            base_currency="JPY",
            quote_currency="INR",
            valuation_date=date(2025, 7, 3),
            as_of_ts=datetime(2025, 7, 3, 23, 59, 59, tzinfo=timezone.utc),
        )
        assert fx_jpy is not None and fx_jpy.rate == Decimal("0.5800000000")
        dir_jpy_usd, inv_jpy_usd = await val_svc._find_fx_pair_candidates(
            from_currency="JPY",
            to_currency="USD",
            valuation_date=date(2025, 7, 3),
            as_of_ts=datetime(2025, 7, 3, 23, 59, 59, tzinfo=timezone.utc),
        )
        assert dir_jpy_usd is None and inv_jpy_usd is not None and inv_jpy_usd.rate == Decimal("148.0000000000")
        resolved_jpy_usd = resolve_fx_rate(
            from_currency="JPY",
            to_currency="USD",
            direct=dir_jpy_usd,
            inverse=inv_jpy_usd,
            valuation_date=date(2025, 7, 3),
            as_of_ts=datetime(2025, 7, 3, 23, 59, 59, tzinfo=timezone.utc),
            valuation_mode="daily_snapshot",
        )
        assert resolved_jpy_usd.rate_type == "INVERSE_DERIVED"
        assert resolved_jpy_usd.provider_code == "fred"
        assert resolved_jpy_usd.rate_used == (Decimal("1") / Decimal("148.0000000000")).quantize(
            Decimal("0.0000000001")
        )

        # Future FX exclusion: seed both a future rate_date (2025-07-15) and a same-date future rate_timestamp
        # (2025-07-03 23:59:59 when querying as_of 12:00:00) and verify historical valuation excludes both.
        s.add(
            CurrencyExchangeRate(
                base_currency="USD",
                quote_currency="INR",
                provider_id=ctx["rbi_id"],
                rate_timestamp=datetime(2025, 7, 15, 7, 30, tzinfo=timezone.utc),
                rate_date=date(2025, 7, 15),
                rate=Decimal("99.9900000000"),
                rate_type="REFERENCE_EOD",
                fetched_at=datetime.now(timezone.utc),
            )
        )
        await s.flush()
        fx_not_future = await val_svc._find_best_fx_row(
            base_currency="USD",
            quote_currency="INR",
            valuation_date=date(2025, 7, 4),
            as_of_ts=datetime(2025, 7, 4, 23, 59, 59, tzinfo=timezone.utc),
        )
        assert fx_not_future is not None
        assert fx_not_future.rate_date == date(2025, 7, 3)
        assert fx_not_future.rate == Decimal("85.5000000000")
        fx_midday = await val_svc._find_best_fx_row(
            base_currency="EUR",
            quote_currency="USD",
            valuation_date=date(2025, 7, 3),
            as_of_ts=datetime(2025, 7, 3, 12, 0, 0, tzinfo=timezone.utc),
        )
        assert fx_midday is None

        # Exact Decimal valuation on 2025-07-03 (RBI 85.50 > FRED 85.20; EOD_CLOSE crypto beats DELAYED):
        # - BTC: 0.5 * 110,000 USD = 55,000 USD * 85.50 = 4,702,500.000000 INR
        # - ETH: 2.0 *   3,000 USD =  6,000 USD * 85.50 =   513,000.000000 INR
        # - Holdings total = 5,215,500.000000 INR
        # - Cash = 100,000.000000 INR
        # - Total portfolio = 5,315,500.000000 INR
        val_res = await val_svc.compute_valuation(
            user_id=uid_a,
            portfolio_id=port_a,
            valuation_date=date(2025, 7, 3),
            as_of_ts=datetime(2025, 7, 3, 23, 59, 59, 999999, tzinfo=timezone.utc),
        )
        await s.commit()

        assert val_res.completeness_status == "COMPLETE"
        assert all(h.price_type == "EOD_CLOSE" for h in val_res.holdings)
        assert val_res.valued_market_value == Decimal("5215500.000000")
        assert val_res.cash_value == Decimal("100000.000000")
        assert val_res.total_market_value == Decimal("5315500.000000")

        after_val_snap = await _protected_snapshot(s, port_a)
        assert after_val_snap["txns"] == baseline_snap["txns"]
        assert after_val_snap["entries"] == baseline_snap["entries"]
        assert after_val_snap["snaps"] == baseline_snap["snaps"]
        assert after_val_snap["lots"] == baseline_snap["lots"]
        assert after_val_snap["disposals"] == baseline_snap["disposals"]
        assert len(after_val_snap["vals"]) == 1

        # 6. Staleness boundaries:
        #    - Crypto lookback is 2 days: 2025-07-05 (+2d) valued; 2025-07-06 (+3d) missing_price_count == 2
        v_c_2d = await val_svc.preview_holdings_valuation(
            user_id=uid_a,
            portfolio_id=port_a,
            valuation_date=date(2025, 7, 5),
            as_of_ts=datetime(2025, 7, 5, 23, 59, 59, tzinfo=timezone.utc),
            valuation_mode="daily_snapshot",
        )
        assert v_c_2d.valued_market_value == Decimal("5215500.000000")
        assert v_c_2d.missing_price_count == 0

        v_c_3d = await val_svc.preview_holdings_valuation(
            user_id=uid_a,
            portfolio_id=port_a,
            valuation_date=date(2025, 7, 6),
            as_of_ts=datetime(2025, 7, 6, 23, 59, 59, tzinfo=timezone.utc),
            valuation_mode="daily_snapshot",
        )
        assert v_c_3d.completeness_status != "COMPLETE"
        assert v_c_3d.missing_price_count == 2

        #    - FX lookback is 7 days: 2025-07-10 (+7d from 2025-07-03) resolved; 2025-07-11 (+8d) missing
        assert (
            await val_svc._find_best_fx_row(
                base_currency="USD",
                quote_currency="INR",
                valuation_date=date(2025, 7, 10),
                as_of_ts=datetime(2025, 7, 10, 23, 59, 59, tzinfo=timezone.utc),
            )
            is not None
        )
        assert (
            await val_svc._find_best_fx_row(
                base_currency="USD",
                quote_currency="INR",
                valuation_date=date(2025, 7, 11),
                as_of_ts=datetime(2025, 7, 11, 23, 59, 59, tzinfo=timezone.utc),
            )
            is None
        )

    # 7. Cross-tenant isolation (Owner B denied read/write on Owner A's credentials, sync runs, and portfolio)
    async with factory() as s:
        with pytest.raises(NotFoundError):
            await PortfolioValuationService(s).preview_holdings_valuation(
                user_id=uid_b, portfolio_id=port_a, valuation_date=date(2025, 7, 3)
            )
        with pytest.raises(NotFoundError):
            await PortfolioValuationService(s).compute_valuation(
                user_id=uid_b, portfolio_id=port_a, valuation_date=date(2025, 7, 3)
            )
        mgmt = MarketDataProviderManagementService(s)
        runs_b, total_b = await mgmt.list_sync_runs(user_id=uid_b, limit=50, offset=0)
        assert runs_b == [] and total_b == 0
        health_b = await mgmt.list_providers_health(user_id=uid_b, is_owner=True)
        assert next(h for h in health_b if h.code == "fred").user_credential_status == "none"
        with pytest.raises(NotFoundError):
            await mgmt.deactivate_user_credential(user_id=uid_b, provider_code="fred")
        assert await _protected_snapshot(s, port_a) == after_val_snap

    # 8. Failed syncs (SSRF, RBI missing working day, uncovered RBI date, FRED 401, Crypto TLS) leave
    #    PriceHistory, CurrencyExchangeRate, and all 6 protected tables unchanged (full-row snapshots)
    async with factory() as s:
        md_before_failures = await _market_data_snapshot(s)

    # 8a. RBI SSRF
    with pytest.raises(ProviderSsrfBlockedError) as exc_rbi_ssrf:
        await sync_svc.sync_fx_rates(
            user_id=uid_a,
            adapter=RbiDbieFxAdapter(
                resilience=coord,
                http_client=SecureProviderHttpClient(
                    allowed_hosts=frozenset({"www.fbil.org.in"}),
                    transport=httpx.MockTransport(
                        lambda _r: httpx.Response(302, headers={"Location": "https://evil.test"})
                    ),
                    dns_resolver=_public_dns,
                ),
            ),
            fx_pairs=[("USD", "INR")],
            from_date=date(2025, 7, 3),
            to_date=date(2025, 7, 3),
        )
    async with factory() as s:
        assert await _protected_snapshot(s, port_a) == after_val_snap
        assert await _market_data_snapshot(s) == md_before_failures

    # 8b. RBI missing working day (empty response on 2025-09-08 working day)
    with pytest.raises(ProviderTransientError) as exc_rbi_miss:
        await sync_svc.sync_fx_rates(
            user_id=uid_a,
            adapter=RbiDbieFxAdapter(
                resilience=coord,
                http_client=SecureProviderHttpClient(
                    allowed_hosts=frozenset({"www.fbil.org.in"}),
                    transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=[])),
                    dns_resolver=_public_dns,
                ),
            ),
            fx_pairs=[("USD", "INR")],
            from_date=date(2025, 9, 8),
            to_date=date(2025, 9, 8),
        )
    assert exc_rbi_miss.value.failure_category == "ARCHIVE_MISSING_FOR_TRADING_DAY"
    async with factory() as s:
        assert await _protected_snapshot(s, port_a) == after_val_snap
        assert await _market_data_snapshot(s) == md_before_failures

    # 8c. Uncovered RBI calendar date (2023-12-29)
    with pytest.raises(ProviderDataValidationError) as exc_rbi_uncov:
        await sync_svc.sync_fx_rates(
            user_id=uid_a,
            adapter=rbi_adapter,
            fx_pairs=[("USD", "INR")],
            from_date=date(2023, 12, 29),
            to_date=date(2023, 12, 29),
        )
    async with factory() as s:
        assert await _protected_snapshot(s, port_a) == after_val_snap
        assert await _market_data_snapshot(s) == md_before_failures

    # 8d. FRED 401 key redaction across exception, formatted logs, MarketDataSyncRun, and AuditEvent
    captured_logs: list[str] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured_logs.append(self.format(record))

    handler = _ListHandler()
    handler.setLevel(logging.INFO)
    handler.setFormatter(RedactingJsonFormatter())
    httpx_logger = logging.getLogger("httpx")
    riaan_logger = logging.getLogger("riaan")
    prev_httpx_level = httpx_logger.level
    httpx_logger.setLevel(logging.INFO)
    httpx_logger.addHandler(handler)
    riaan_logger.addHandler(handler)
    try:
        with pytest.raises(ProviderAuthError) as exc_fred_401:
            await sync_svc.sync_fx_rates(
                user_id=uid_a,
                adapter=FredFxAdapter(
                    resilience=coord,
                    http_client=SecureProviderHttpClient(
                        allowed_hosts=frozenset({"api.stlouisfed.org"}),
                        transport=httpx.MockTransport(lambda _r: httpx.Response(401)),
                        dns_resolver=_public_dns,
                    ),
                ),
                fx_pairs=[("USD", "INR")],
                from_date=date(2025, 7, 3),
                to_date=date(2025, 7, 3),
            )
    finally:
        httpx_logger.removeHandler(handler)
        riaan_logger.removeHandler(handler)
        httpx_logger.setLevel(prev_httpx_level)

    assert fred_secret not in str(exc_fred_401.value)
    assert len(captured_logs) >= 1
    assert any("DEXINUS" in line and "[REDACTED]" in line for line in captured_logs)
    assert all(fred_secret not in line for line in captured_logs)
    async with factory() as s:
        assert await _protected_snapshot(s, port_a) == after_val_snap
        assert await _market_data_snapshot(s) == md_before_failures
        fred_run_id = getattr(exc_fred_401.value, "sync_run_id")
        fred_run = await s.get(MarketDataSyncRun, fred_run_id)
        assert fred_run is not None
        assert fred_run.status == "FAILED"
        assert fred_run.error_summary is not None
        assert fred_secret not in fred_run.error_summary
        assert fred_secret not in repr(fred_run.sanitized_params_json)
        audit_rows = list(
            (await s.execute(select(AuditEvent).where(AuditEvent.actor_id == uid_a))).scalars().all()
        )
        assert len(audit_rows) >= 1
        assert all(fred_secret not in repr(a.action_metadata) for a in audit_rows)

    # 8e. Crypto TLS failure fatal even with fail_fast=False
    def _tls_fail(_r: httpx.Request) -> httpx.Response:
        try:
            raise ssl.SSLError("CERTIFICATE_VERIFY_FAILED")
        except ssl.SSLError as ssl_exc:
            raise httpx.ConnectError("TLS failure") from ssl_exc

    with pytest.raises(ProviderTransientError) as exc_crypto_tls:
        await sync_svc.sync_prices(
            user_id=uid_a,
            adapter=CcxtPublicCryptoAdapter(
                resilience=coord,
                http_client=SecureProviderHttpClient(
                    allowed_hosts=frozenset({"data-api.binance.vision"}),
                    transport=httpx.MockTransport(_tls_fail),
                    dns_resolver=_public_dns,
                ),
            ),
            instrument_ids=[inst_btc],
            preferred_id_types=("coingecko_id",),
            from_date=d_crypto,
            to_date=d_crypto,
            fail_fast=False,
        )
    assert exc_crypto_tls.value.failure_category == "TLS_HANDSHAKE_FAILED"

    async with factory() as s:
        assert await _market_data_snapshot(s) == md_before_failures
        assert await _protected_snapshot(s, port_a) == after_val_snap

        for exc_obj, exp_cat in [
            (exc_rbi_ssrf.value, "SSRF_BLOCKED"),
            (exc_rbi_miss.value, "ARCHIVE_MISSING_FOR_TRADING_DAY"),
            (exc_rbi_uncov.value, "INVALID_PROVIDER_PAYLOAD"),
            (exc_fred_401.value, "AUTH_FAILED"),
            (exc_crypto_tls.value, "TLS_HANDSHAKE_FAILED"),
        ]:
            run_row = await s.get(MarketDataSyncRun, getattr(exc_obj, "sync_run_id"))
            assert run_row is not None
            assert run_row.status == "FAILED"
            assert run_row.failure_category == exp_cat
            assert fred_secret not in (run_row.error_summary or "")
