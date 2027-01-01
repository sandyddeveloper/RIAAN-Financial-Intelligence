"""PostgreSQL 18 integration tests for Phase A5.1 RBI/FRED FX & CCXT Public Crypto adapters."""

from __future__ import annotations

import socket
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.accounting.errors import InvalidFinancialValueError
from app.accounting.services.market_data_providers import (
    CcxtPublicCryptoAdapter,
    FredFxAdapter,
    KeyringSecretCipher,
    MarketDataProviderManagementService,
    MarketDataSyncService,
    ProviderAuthError,
    ProviderResilienceCoordinator,
    ProviderSymbolNotFoundError,
    RbiDbieFxAdapter,
    SecureProviderHttpClient,
    validate_provider_capabilities,
)
from app.core.security import hash_password
from app.db.models.accounting import (
    AssetCategory,
    CurrencyExchangeRate,
    FinancialInstrument,
    InstrumentIdentifier,
    MarketDataSyncRun,
    PortfolioValuation,
    PositionSnapshot,
    PriceHistory,
    TaxLot,
    TaxLotDisposal,
    Transaction,
    TransactionEntry,
)
from app.db.models.connections import DataProvider, ProviderInstrumentMapping
from app.db.models.user import User
from cryptography.fernet import Fernet
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


def _public_dns(host: str, port: int, **_: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def _full_row_tuple(row: Any) -> tuple[tuple[str, str], ...]:
    return tuple((col.name, repr(getattr(row, col.name))) for col in row.__table__.columns)


async def _protected_snapshot(s: AsyncSession) -> dict[str, Any]:
    txns = [_full_row_tuple(r) for r in (await s.execute(select(Transaction).order_by(Transaction.id))).scalars().all()]
    entries = [_full_row_tuple(r) for r in (await s.execute(select(TransactionEntry).order_by(TransactionEntry.id))).scalars().all()]
    snaps = [_full_row_tuple(r) for r in (await s.execute(select(PositionSnapshot).order_by(PositionSnapshot.id))).scalars().all()]
    lots = [_full_row_tuple(r) for r in (await s.execute(select(TaxLot).order_by(TaxLot.id))).scalars().all()]
    disposals = [_full_row_tuple(r) for r in (await s.execute(select(TaxLotDisposal).order_by(TaxLotDisposal.id))).scalars().all()]
    vals = [_full_row_tuple(r) for r in (await s.execute(select(PortfolioValuation).order_by(PortfolioValuation.id))).scalars().all()]
    return {
        "counts": (len(txns), len(entries), len(snaps), len(lots), len(disposals), len(vals)),
        "txns": txns,
        "entries": entries,
        "snaps": snaps,
        "lots": lots,
        "disposals": disposals,
        "vals": vals,
    }


async def test_a51_capabilities_rbi_fred_fx_and_crypto_sync_pg(
    db_engine: AsyncEngine,
) -> None:
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    keyring = KeyringSecretCipher({1: Fernet.generate_key().decode("utf-8")}, primary_version=1)
    coord = ProviderResilienceCoordinator(factory, failure_threshold=20)
    svc = MarketDataSyncService(factory, keyring=keyring, resilience=coord)

    async with factory() as s:
        async with s.begin():
            uid = uuid4()
            s.add(
                User(
                    id=uid,
                    email=f"a51_{uid.hex[:8]}@example.com",
                    password_hash=hash_password("StrongPass123!"),
                    display_name="A5.1 User",
                    role="owner",
                    is_active=True,
                )
            )
            await s.flush()

            rbi_prov = (
                await s.execute(select(DataProvider).where(DataProvider.code == "rbi_dbie"))
            ).scalar_one()
            fred_prov = (
                await s.execute(select(DataProvider).where(DataProvider.code == "fred"))
            ).scalar_one()
            ccxt_prov = (
                await s.execute(select(DataProvider).where(DataProvider.code == "ccxt_public"))
            ).scalar_one()

            yfinance_prov = (
                await s.execute(select(DataProvider).where(DataProvider.code == "yfinance"))
            ).scalar_one()

            # Verify migration 0011 capabilities
            assert validate_provider_capabilities(rbi_prov.capabilities_json).supports_fx is True
            assert validate_provider_capabilities(fred_prov.capabilities_json).supports_fx is True
            assert validate_provider_capabilities(ccxt_prov.capabilities_json).supported_asset_groups == ["crypto"]

            crypto_cat = (
                await s.execute(
                    select(AssetCategory)
                    .where(AssetCategory.asset_group == "crypto")
                    .limit(1)
                )
            ).scalar_one()
            btc = FinancialInstrument(
                category_id=crypto_cat.id,
                canonical_symbol=f"BTC_{uid.hex[:6]}",
                name="Bitcoin A5.1",
                exchange_code="BINANCE",
                currency="USD",
                quantity_scale=8,
                allows_fractional=True,
                valuation_basis="market_close",
                allows_short=False,
            )
            eth_foreign = FinancialInstrument(
                category_id=crypto_cat.id,
                canonical_symbol=f"ETH_{uid.hex[:6]}",
                name="Ethereum Foreign Mapping Only",
                exchange_code="BINANCE",
                currency="USD",
                quantity_scale=8,
                allows_fractional=True,
                valuation_basis="market_close",
                allows_short=False,
            )
            fake_cg = FinancialInstrument(
                category_id=crypto_cat.id,
                canonical_symbol=f"FAKE_{uid.hex[:6]}",
                name="Fake Unlisted Exchange-Looking CG ID",
                exchange_code="BINANCE",
                currency="USD",
                quantity_scale=8,
                allows_fractional=True,
                valuation_basis="market_close",
                allows_short=False,
            )
            s.add_all([btc, eth_foreign, fake_cg])
            await s.flush()
            # Provider-scoped DB mapping on ccxt_public for btc; eth_foreign only has a yfinance mapping;
            # fake_cg has a generic coingecko_id='FOOBARUSDT' (plausible exchange pair, NOT allowlisted)
            s.add_all(
                [
                    ProviderInstrumentMapping(
                        provider_id=ccxt_prov.id,
                        instrument_id=btc.id,
                        provider_symbol="BTCUSDT",
                        is_active=True,
                    ),
                    ProviderInstrumentMapping(
                        provider_id=yfinance_prov.id,
                        instrument_id=eth_foreign.id,
                        provider_symbol="ETH-USD",
                        is_active=True,
                    ),
                    InstrumentIdentifier(
                        instrument_id=fake_cg.id,
                        id_type="coingecko_id",
                        id_value="FOOBARUSDT",
                        is_primary=True,
                    ),
                ]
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

    async with factory() as s:
        baseline_snap = await _protected_snapshot(s)

    # 1. Unsupported run types fail closed (PRICES on rbi_dbie, FX on ccxt_public)
    rbi_adapter = RbiDbieFxAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"www.fbil.org.in"}),
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(
                    200,
                    json=[
                        {"processRunDate": "03-07-2025", "currencyPair": "USD / INR", "rate": "85.5000"},
                        {"processRunDate": "03-07-2025", "currencyPair": "100 JPY / INR", "rate": "58.0000"},
                    ],
                )
            ),
            dns_resolver=_public_dns,
        ),
    )
    with pytest.raises(InvalidFinancialValueError):
        await svc.sync_prices(
            user_id=uid,
            adapter=rbi_adapter,
            instrument_ids=[btc.id],
            preferred_id_types=("coingecko_id",),
            from_date=date(2025, 7, 3),
            to_date=date(2025, 7, 3),
        )
    async with factory() as s:
        assert await _protected_snapshot(s) == baseline_snap

    # 2. RBI/FBIL FX sync (USD/INR & JPY/INR with per-100 JPY normalization)
    r_rbi = await svc.sync_fx_rates(
        user_id=uid,
        adapter=rbi_adapter,
        fx_pairs=[("USD", "INR"), ("JPY", "INR")],
        from_date=date(2025, 7, 3),
        to_date=date(2025, 7, 3),
    )
    assert r_rbi.status == "COMPLETED"
    assert r_rbi.ingested_count == 2
    async with factory() as s:
        assert await _protected_snapshot(s) == baseline_snap

    # 3. FRED FX sync requires BYOK key, redacts key on failure, and stores 23:59:59 UTC timestamp
    fred_secret = "FRED_BYOK_SECRET_KEY_A51"
    async with factory() as s:
        await MarketDataProviderManagementService(s).rotate_user_credential(
            provider_code="fred",
            user_id=uid,
            api_key=fred_secret,
            keyring=keyring,
        )
        await s.commit()

    def _fred_handler(request: httpx.Request) -> httpx.Response:
        assert f"api_key={fred_secret}" in str(request.url)
        return httpx.Response(
            200,
            json={"observations": [{"date": "2025-07-03", "value": "85.4500"}]},
        )

    fred_adapter = FredFxAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"api.stlouisfed.org"}),
            transport=httpx.MockTransport(_fred_handler),
            dns_resolver=_public_dns,
        ),
    )
    r_fred = await svc.sync_fx_rates(
        user_id=uid,
        adapter=fred_adapter,
        fx_pairs=[("USD", "INR")],
        from_date=date(2025, 7, 3),
        to_date=date(2025, 7, 3),
    )
    assert r_fred.status == "COMPLETED"
    assert r_fred.ingested_count == 1
    async with factory() as s:
        assert await _protected_snapshot(s) == baseline_snap

    # 401 failure on FRED redacts API key from persisted MarketDataSyncRun.error_summary
    fred_fail = FredFxAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"api.stlouisfed.org"}),
            transport=httpx.MockTransport(lambda _r: httpx.Response(401)),
            dns_resolver=_public_dns,
        ),
    )
    with pytest.raises(ProviderAuthError) as exc_fred_auth:
        await svc.sync_fx_rates(
            user_id=uid,
            adapter=fred_fail,
            fx_pairs=[("USD", "INR")],
            from_date=date(2025, 7, 3),
            to_date=date(2025, 7, 3),
        )
    assert fred_secret not in str(exc_fred_auth.value)
    async with factory() as s:
        run_auth = await s.get(MarketDataSyncRun, getattr(exc_fred_auth.value, "sync_run_id"))
        assert run_auth is not None and run_auth.status == "FAILED"
        assert fred_secret not in (run_auth.error_summary or "")

        fx_rows = list(
            (
                await s.execute(
                    select(CurrencyExchangeRate).where(
                        CurrencyExchangeRate.rate_date == date(2025, 7, 3),
                        CurrencyExchangeRate.provider_id.in_([rbi_prov.id, fred_prov.id]),
                    )
                )
            )
            .scalars()
            .all()
        )
        jpy_row = next(r for r in fx_rows if r.base_currency == "JPY")
        assert jpy_row.rate == Decimal("0.5800000000")
        fred_row = next(r for r in fx_rows if r.provider_id == fred_prov.id)
        assert fred_row.rate_timestamp == datetime(2025, 7, 3, 23, 59, 59, tzinfo=timezone.utc)
        assert await _protected_snapshot(s) == baseline_snap

    # 4. Crypto sync:
    #    - Generic coingecko_id='FOOBARUSDT' (plausible exchange symbol, not allowlisted) is rejected
    #    - Default allow_usdt_as_usd=False rejects BTCUSDT for USD-denominated instrument
    #    - Mapping belonging to another provider (yfinance) cannot be reused for ccxt_public
    #    - Explicit allow_usdt_as_usd=True ingests EOD_CLOSE cleanly
    open_ms = int(datetime(2025, 7, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    close_ms = int(datetime(2025, 7, 1, 23, 59, 59, 999000, tzinfo=timezone.utc).timestamp() * 1000)
    crypto_transport = httpx.MockTransport(
        lambda _r: httpx.Response(
            200,
            json=[[open_ms, "100000", "105000", "99000", "104000", "500", close_ms]],
        )
    )
    crypto_default = CcxtPublicCryptoAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"data-api.binance.vision"}),
            transport=crypto_transport,
            dns_resolver=_public_dns,
        ),
        expected_currencies={btc.id: "USD"},
        now_provider=lambda: datetime(2025, 7, 2, 0, 0, 0, tzinfo=timezone.utc),
    )
    r_fake_cg = await svc.sync_prices(
        user_id=uid,
        adapter=crypto_default,
        instrument_ids=[fake_cg.id],
        preferred_id_types=("coingecko_id",),
        from_date=date(2025, 7, 1),
        to_date=date(2025, 7, 1),
    )
    assert r_fake_cg.status == "FAILED"
    assert r_fake_cg.error_count == 1
    assert r_fake_cg.ingested_count == 0
    async with factory() as s:
        assert await _protected_snapshot(s) == baseline_snap
    with pytest.raises(ProviderSymbolNotFoundError):
        await svc.sync_prices(
            user_id=uid,
            adapter=crypto_default,
            instrument_ids=[eth_foreign.id],
            preferred_id_types=("coingecko_id",),
            from_date=date(2025, 7, 1),
            to_date=date(2025, 7, 1),
        )
    async with factory() as s:
        assert await _protected_snapshot(s) == baseline_snap
    r_def = await svc.sync_prices(
        user_id=uid,
        adapter=crypto_default,
        instrument_ids=[btc.id],
        preferred_id_types=("coingecko_id",),
        from_date=date(2025, 7, 1),
        to_date=date(2025, 7, 1),
    )
    assert r_def.status == "FAILED"
    assert r_def.error_count == 1
    assert r_def.ingested_count == 0
    async with factory() as s:
        assert await _protected_snapshot(s) == baseline_snap

    crypto_adapter = CcxtPublicCryptoAdapter(
        resilience=coord,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"data-api.binance.vision"}),
            transport=crypto_transport,
            dns_resolver=_public_dns,
        ),
        expected_currencies={btc.id: "USD"},
        allow_usdt_as_usd=True,
        now_provider=lambda: datetime(2025, 7, 2, 0, 0, 0, tzinfo=timezone.utc),
    )
    r_crypto = await svc.sync_prices(
        user_id=uid,
        adapter=crypto_adapter,
        instrument_ids=[btc.id],
        preferred_id_types=("coingecko_id",),
        from_date=date(2025, 7, 1),
        to_date=date(2025, 7, 1),
    )
    assert r_crypto.status == "COMPLETED"
    assert r_crypto.ingested_count == 1

    async with factory() as s:
        px_row = (
            await s.execute(select(PriceHistory).where(PriceHistory.instrument_id == btc.id))
        ).scalar_one()
        assert px_row.price_type == "EOD_CLOSE"
        assert px_row.currency == "USD"
        assert px_row.close_price == Decimal("104000.00000000")
        assert await _protected_snapshot(s) == baseline_snap
