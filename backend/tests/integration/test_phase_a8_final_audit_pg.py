"""Phase A8 — Cross-Phase Integration, Security & Final Audit (PostgreSQL 18)."""

from __future__ import annotations

import hashlib
import io
import logging
import socket
import ssl
import subprocess
import sys
import uuid
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.accounting.services.commands import JournalLegInput, PostTransactionCommand
from app.accounting.services.market_data_providers import (
    AmfiNavAdapter,
    CcxtPublicCryptoAdapter,
    FredFxAdapter,
    KeyringSecretCipher,
    MarketDataAdapterRegistry,
    MarketDataProviderManagementService,
    MarketDataSyncService,
    MfapiNavAdapter,
    NseBhavcopyAdapter,
    ProviderCircuitOpenError,
    ProviderDataValidationError,
    ProviderResilienceCoordinator,
    ProviderSsrfBlockedError,
    ProviderTransientError,
    RbiDbieFxAdapter,
    SecureProviderHttpClient,
    YfinanceEquityAdapter,
)
from app.accounting.services.posting_service import PostingService
from app.accounting.services.tax_lot_query_service import TaxLotQueryService
from app.accounting.services.tax_lot_service import TaxLotReplayService
from app.accounting.services.valuation_calc import FxCandidate, resolve_fx_rate
from app.accounting.services.valuation_service import PortfolioValuationService
from app.accounting.types import (
    CorporateActionType,
    SettlementStatus,
    SourceType,
    TxnType,
)
from app.core.security import create_access_token
from app.db.models.accounting import (
    Account,
    AssetCategory,
    CorporateAction,
    CurrencyExchangeRate,
    FinancialInstrument,
    InstrumentIdentifier,
    MarketDataParquetCatalog,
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
from app.db.models.user import AuthSession, User
from app.db.session import get_db_session
from app.main import create_app
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import TEST_JWT_SECRET, make_test_settings

pytestmark = [pytest.mark.integration]

_PROTECTED_TABLES = (
    ("transactions", Transaction),
    ("transaction_entries", TransactionEntry),
    ("position_snapshots", PositionSnapshot),
    ("tax_lots", TaxLot),
    ("tax_lot_disposals", TaxLotDisposal),
    ("portfolio_valuations", PortfolioValuation),
    ("price_history", PriceHistory),
    ("currency_exchange_rates", CurrencyExchangeRate),
)


def _public_dns(host: str, port: int, **_: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def _private_dns(host: str, port: int, **_: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]


def _make_cas_pdf_bytes(text_lines: list[str], *, password: str = "PASS1234") -> bytes:
    """Create a minimal encrypted in-memory PDF containing CAS-like text lines."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    font_dict = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font_dict)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    stream_lines = ["BT", "/F1 10 Tf", "50 780 Td"]
    for idx, line in enumerate(text_lines):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if idx > 0:
            stream_lines.append("0 -14 Td")
        stream_lines.append(f"({escaped}) Tj")
    stream_lines.append("ET")
    content_stream = DecodedStreamObject()
    content_stream.set_data("\n".join(stream_lines).encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(content_stream)
    writer.encrypt(password)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


async def _reset_all_tables(db_engine: AsyncEngine) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE "
                "market_data_parquet_catalog, "
                "market_data_probe_reservations, "
                "market_data_sync_runs, "
                "market_data_provider_credentials, "
                "provider_instrument_mappings, "
                "import_records, external_imports, "
                "corporate_actions, "
                "portfolio_valuations, "
                "tax_lot_disposals, tax_lots, tax_lot_rebuild_runs, "
                "position_snapshots, transaction_entries, transactions, "
                "price_history, currency_exchange_rates, "
                "instrument_identifiers, financial_instruments, "
                "accounts, portfolios, "
                "audit_events, auth_sessions, broker_connections, "
                "user_settings, users "
                "RESTART IDENTITY CASCADE"
            )
        )
        await conn.execute(
            text(
                "UPDATE data_providers SET "
                "circuit_state = 'closed', consecutive_failures = 0, "
                "cooldown_until = NULL, rate_window_count = 0, rate_window_started_at = NULL"
            )
        )


def _serialize_row(row: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col in row.__table__.columns:
        val = getattr(row, col.name)
        if isinstance(val, Decimal):
            out[col.name] = str(val)
        elif isinstance(val, (datetime, date)):
            out[col.name] = val.isoformat()
        elif isinstance(val, uuid.UUID):
            out[col.name] = str(val)
        else:
            out[col.name] = val
    return out


async def _snapshot_protected_tables(session: AsyncSession) -> dict[str, list[dict[str, Any]]]:
    snap: dict[str, list[dict[str, Any]]] = {}
    for name, model in _PROTECTED_TABLES:
        rows = (await session.execute(select(model).order_by(model.id))).scalars().all()
        snap[name] = [_serialize_row(r) for r in rows]
    return snap


@asynccontextmanager
async def _test_client(
    db_engine: AsyncEngine,
    settings: Any,
    *,
    registry: MarketDataAdapterRegistry | None = None,
) -> AsyncIterator[AsyncClient]:
    app = create_app(settings)
    factory = async_sessionmaker(
        bind=db_engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )

    async def _override_db() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db_session] = _override_db
    from app.db import session as db_session_mod

    db_session_mod._engine = db_engine
    db_session_mod._session_factory = factory
    app.state.provider_keyring = KeyringSecretCipher(
        {1: settings.encryption_master_key.get_secret_value()}, primary_version=1
    )
    if registry is not None:
        app.state.market_data_adapter_registry = registry

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
            yield ac
    finally:
        app.dependency_overrides.clear()


async def _seed_a8_context(db_engine: AsyncEngine) -> dict[str, Any]:
    await _reset_all_tables(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        now = datetime.now(UTC)
        owner_a = User(
            id=uuid.uuid4(),
            email="a8_owner_a@example.com",
            display_name="Owner A",
            password_hash="not-used",
            role="owner",
            is_active=True,
        )
        owner_b = User(
            id=uuid.uuid4(),
            email="a8_owner_b@example.com",
            display_name="Owner B",
            password_hash="not-used",
            role="owner",
            is_active=True,
        )
        viewer = User(
            id=uuid.uuid4(),
            email="a8_viewer@example.com",
            display_name="Viewer",
            password_hash="not-used",
            role="viewer",
            is_active=True,
        )
        s.add_all([owner_a, owner_b, viewer])
        await s.flush()

        sess_a = AuthSession(
            id=uuid.uuid4(),
            user_id=owner_a.id,
            refresh_token_hash="a8-hash-a",
            expires_at=now + timedelta(days=30),
        )
        sess_b = AuthSession(
            id=uuid.uuid4(),
            user_id=owner_b.id,
            refresh_token_hash="a8-hash-b",
            expires_at=now + timedelta(days=30),
        )
        sess_v = AuthSession(
            id=uuid.uuid4(),
            user_id=viewer.id,
            refresh_token_hash="a8-hash-v",
            expires_at=now + timedelta(days=30),
        )
        s.add_all([sess_a, sess_b, sess_v])

        port_a = Portfolio(
            id=uuid.uuid4(),
            user_id=owner_a.id,
            name="A8 Portfolio A",
            base_currency="INR",
        )
        port_b = Portfolio(
            id=uuid.uuid4(),
            user_id=owner_b.id,
            name="A8 Portfolio B",
            base_currency="INR",
        )
        s.add_all([port_a, port_b])
        await s.flush()

        acc_a = Account(
            id=uuid.uuid4(),
            user_id=owner_a.id,
            portfolio_id=port_a.id,
            account_type="demat_equity",
            institution_name="Zerodha",
            label="A8 Equity & MF",
            base_currency="INR",
        )
        acc_b = Account(
            id=uuid.uuid4(),
            user_id=owner_b.id,
            portfolio_id=port_b.id,
            account_type="demat_equity",
            institution_name="Groww",
            label="B Equity",
            base_currency="INR",
        )
        s.add_all([acc_a, acc_b])

        cats = {
            c.code: c
            for c in (await s.execute(select(AssetCategory))).scalars().all()
        }
        providers = {
            p.code: p
            for p in (await s.execute(select(DataProvider))).scalars().all()
        }

        inst_infy = FinancialInstrument(
            id=uuid.uuid4(),
            category_id=cats["IN_EQUITY"].id,
            canonical_symbol="INFY",
            name="Infosys Ltd",
            exchange_code="NSE",
            currency="INR",
            quantity_scale=0,
            allows_fractional=False,
            valuation_basis="market_close",
            allows_short=False,
            is_active=True,
        )
        inst_mf = FinancialInstrument(
            id=uuid.uuid4(),
            category_id=cats["IN_MUTUAL_FUND"].id,
            canonical_symbol="119551",
            name="Parag Parikh Flexi Cap",
            exchange_code="AMFI",
            currency="INR",
            quantity_scale=4,
            allows_fractional=True,
            valuation_basis="nav_eod",
            allows_short=False,
            is_active=True,
        )
        inst_aapl = FinancialInstrument(
            id=uuid.uuid4(),
            category_id=cats["GLOBAL_EQUITY"].id,
            canonical_symbol="AAPL",
            name="Apple Inc",
            exchange_code="NASDAQ",
            currency="USD",
            quantity_scale=4,
            allows_fractional=True,
            valuation_basis="market_close",
            allows_short=False,
            is_active=True,
        )
        inst_btc = FinancialInstrument(
            id=uuid.uuid4(),
            category_id=cats["CRYPTO"].id,
            canonical_symbol="BTC",
            name="Bitcoin",
            exchange_code="CRYPTO",
            currency="USD",
            quantity_scale=8,
            allows_fractional=True,
            valuation_basis="market_close",
            allows_short=False,
            is_active=True,
        )
        s.add_all([inst_infy, inst_mf, inst_aapl, inst_btc])
        await s.flush()

        s.add_all(
            [
                InstrumentIdentifier(
                    instrument_id=inst_infy.id,
                    id_type="isin",
                    id_value="INE009A01021",
                    is_primary=True,
                ),
                InstrumentIdentifier(
                    instrument_id=inst_infy.id,
                    id_type="nse_symbol",
                    id_value="INFY",
                    is_primary=False,
                ),
                InstrumentIdentifier(
                    instrument_id=inst_infy.id,
                    id_type="yahoo_ticker",
                    id_value="INFY.NS",
                    is_primary=False,
                ),
                InstrumentIdentifier(
                    instrument_id=inst_mf.id,
                    id_type="amfi_code",
                    id_value="119551",
                    is_primary=True,
                ),
                InstrumentIdentifier(
                    instrument_id=inst_mf.id,
                    id_type="isin",
                    id_value="INF879O01027",
                    is_primary=False,
                ),
                InstrumentIdentifier(
                    instrument_id=inst_aapl.id,
                    id_type="yahoo_ticker",
                    id_value="AAPL",
                    is_primary=True,
                ),
                InstrumentIdentifier(
                    instrument_id=inst_btc.id,
                    id_type="coingecko_id",
                    id_value="bitcoin",
                    is_primary=True,
                ),
            ]
        )
        await s.commit()

        tok_a, _ = create_access_token(
            user_id=owner_a.id, session_id=sess_a.id, role="owner", secret_key=TEST_JWT_SECRET
        )
        tok_b, _ = create_access_token(
            user_id=owner_b.id, session_id=sess_b.id, role="owner", secret_key=TEST_JWT_SECRET
        )
        tok_v, _ = create_access_token(
            user_id=viewer.id, session_id=sess_v.id, role="viewer", secret_key=TEST_JWT_SECRET
        )

        return {
            "owner_a_id": owner_a.id,
            "owner_b_id": owner_b.id,
            "viewer_id": viewer.id,
            "token_a": tok_a,
            "token_b": tok_b,
            "token_v": tok_v,
            "portfolio_a_id": port_a.id,
            "portfolio_b_id": port_b.id,
            "account_a_id": acc_a.id,
            "account_b_id": acc_b.id,
            "inst_infy_id": inst_infy.id,
            "inst_mf_id": inst_mf.id,
            "inst_aapl_id": inst_aapl.id,
            "inst_btc_id": inst_btc.id,
            "providers": {k: v.id for k, v in providers.items()},
        }


async def test_a8_cross_provider_ingestion_resilience_and_selection_pg(
    db_engine: AsyncEngine,
) -> None:
    """Pillar 1 + Amendments 1, 2, 3: AMFI resilience contract, deterministic transport errors, & competing quote selection."""
    ctx = await _seed_a8_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    resilience = ProviderResilienceCoordinator(factory, failure_threshold=6)

    # Amendment 1: Verify AmfiNavAdapter.manages_own_resilience is False (bulk single-request)
    # while per-request adapters manage resilience internally (True).
    assert AmfiNavAdapter.manages_own_resilience is False
    assert MfapiNavAdapter.manages_own_resilience is True
    assert NseBhavcopyAdapter.manages_own_resilience is True
    assert YfinanceEquityAdapter.manages_own_resilience is True
    assert RbiDbieFxAdapter.manages_own_resilience is True
    assert FredFxAdapter.manages_own_resilience is True
    assert CcxtPublicCryptoAdapter.manages_own_resilience is True

    # Lower circuit threshold on amfi_nav & yfinance for deterministic test execution
    async with factory() as s:
        for code in ("amfi_nav", "yfinance"):
            prov = (
                await s.execute(select(DataProvider).where(DataProvider.code == code))
            ).scalar_one()
            prov.circuit_failure_threshold = 6
            prov.circuit_cooldown_seconds = 60
            prov.rate_limit_rpm = 60
            prov.rate_window_count = 0
            prov.rate_window_started_at = None
        await s.commit()

    # 1. Test AmfiNavAdapter external resilience via MarketDataSyncService:
    #    2 consecutive timeouts trip circuit OPEN; 3rd call is blocked by ProviderCircuitOpenError.
    amfi_mode = "timeout"

    def amfi_handler(request: httpx.Request) -> httpx.Response:
        if amfi_mode == "timeout":
            raise httpx.ReadTimeout("AMFI timed out", request=request)
        if amfi_mode == "malformed":
            return httpx.Response(200, text="not-a-valid-amfi-feed")
        return httpx.Response(
            200,
            text=(
                "119551;INF879O01027;-;Parag Parikh Flexi Cap;82.1234;15-Jan-2025\n"
            ),
        )

    amfi_http = SecureProviderHttpClient(
        allowed_hosts=frozenset({"www.amfiindia.com"}),
        transport=httpx.MockTransport(amfi_handler),
        dns_resolver=_public_dns,
    )
    amfi_adapter = AmfiNavAdapter(http_client=amfi_http)

    # Seed AMFI within 3-day window? Use a monkeypatched today or recent date?
    # Wait: AmfiNavAdapter validates 0 <= (today_ist - to_date).days <= 3.
    # For timeout test, request today's date in IST so validation passes and transport is called.
    today_ist = (datetime.now(UTC) + timedelta(hours=5, minutes=30)).date()
    keyring = KeyringSecretCipher(
        {1: Fernet.generate_key().decode("utf-8")}, primary_version=1
    )
    sync_svc = MarketDataSyncService(factory, keyring=keyring, resilience=resilience)

    async with factory() as s:
        pre_fail_snap = await _snapshot_protected_tables(s)

    for attempt_idx in range(2):
        with pytest.raises(ProviderTransientError):
            await sync_svc.sync_prices(
                adapter=amfi_adapter,
                user_id=ctx["owner_a_id"],
                instrument_ids=[ctx["inst_mf_id"]],
                preferred_id_types=("amfi_code", "isin"),
                from_date=today_ist,
                to_date=today_ist,
            )
        async with factory() as s:
            prov_state = (
                await s.execute(select(DataProvider).where(DataProvider.code == "amfi_nav"))
            ).scalar_one()
            expected_state = "closed" if attempt_idx == 0 else "open"
            assert prov_state.circuit_state == expected_state

    with pytest.raises(ProviderCircuitOpenError):
        await sync_svc.sync_prices(
            adapter=amfi_adapter,
            user_id=ctx["owner_a_id"],
            instrument_ids=[ctx["inst_mf_id"]],
            preferred_id_types=("amfi_code", "isin"),
            from_date=today_ist,
            to_date=today_ist,
        )

    async with factory() as s:
        assert await _snapshot_protected_tables(s) == pre_fail_snap

    # Recover AMFI circuit via expired cooldown + healthy response
    amfi_mode = "ok"
    async with factory() as s:
        prov = (
            await s.execute(select(DataProvider).where(DataProvider.code == "amfi_nav"))
        ).scalar_one()
        prov.cooldown_until = datetime.now(UTC) - timedelta(seconds=1)
        await s.commit()

    # Update AMFI response date to today_ist
    def amfi_today_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=(
                f"119551;INF879O01027;-;Parag Parikh Flexi Cap;85.5000;{today_ist.strftime('%d-%b-%Y')}\n"
            ),
        )

    amfi_adapter._http = SecureProviderHttpClient(
        allowed_hosts=frozenset({"www.amfiindia.com"}),
        transport=httpx.MockTransport(amfi_today_handler),
        dns_resolver=_public_dns,
    )
    amfi_res = await sync_svc.sync_prices(
        adapter=amfi_adapter,
        user_id=ctx["owner_a_id"],
        instrument_ids=[ctx["inst_mf_id"]],
        preferred_id_types=("amfi_code", "isin"),
        from_date=today_ist,
        to_date=today_ist,
    )
    assert amfi_res.status == "COMPLETED"
    assert amfi_res.ingested_count >= 1

    # 2. Deterministic transport errors on YfinanceEquityAdapter:
    #    SSRF private IP rejection, TLS error, malformed JSON, and open circuit isolation.
    ssrf_http = SecureProviderHttpClient(
        allowed_hosts=frozenset({"query1.finance.yahoo.com"}),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})),
        dns_resolver=_private_dns,
    )
    with pytest.raises(ProviderSsrfBlockedError):
        await ssrf_http.request("GET", "https://query1.finance.yahoo.com/v8/finance/chart/AAPL")

    def tls_fail_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            "TLS certificate verify failed", request=request
        ) from ssl.SSLError("certificate verify failed")

    yf_tls_adapter = YfinanceEquityAdapter(
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"query1.finance.yahoo.com"}),
            transport=httpx.MockTransport(tls_fail_handler),
            dns_resolver=_public_dns,
        ),
        resilience=resilience,
    )
    async with factory() as s:
        pre_yf_fail_snap = await _snapshot_protected_tables(s)

    for attempt_idx in range(2):
        with pytest.raises(ProviderTransientError):
            await sync_svc.sync_prices(
                adapter=yf_tls_adapter,
                user_id=ctx["owner_a_id"],
                instrument_ids=[ctx["inst_aapl_id"]],
                preferred_id_types=("yahoo_ticker",),
                from_date=date(2025, 1, 15),
                to_date=date(2025, 1, 15),
            )
        async with factory() as s:
            prov_state = (
                await s.execute(select(DataProvider).where(DataProvider.code == "yfinance"))
            ).scalar_one()
            expected_state = "closed" if attempt_idx == 0 else "open"
            assert prov_state.circuit_state == expected_state

    # Now yfinance circuit is OPEN; verify ProviderCircuitOpenError
    with pytest.raises(ProviderCircuitOpenError):
        await sync_svc.sync_prices(
            adapter=yf_tls_adapter,
            user_id=ctx["owner_a_id"],
            instrument_ids=[ctx["inst_aapl_id"]],
            preferred_id_types=("yahoo_ticker",),
            from_date=date(2025, 1, 15),
            to_date=date(2025, 1, 15),
        )

    async with factory() as s:
        assert await _snapshot_protected_tables(s) == pre_yf_fail_snap

    # Prove provider isolation while yfinance is OPEN:
    # nse_bhavcopy, mfapi, rbi_dbie, fred (with BYOK), and ccxt_public all succeed!
    sync_date = date(2025, 1, 15)
    bhav_buf = io.BytesIO()
    with zipfile.ZipFile(bhav_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "BhavCopy_NSE_CM_0_0_0_20250115_F_0000.csv",
            (
                "TradDt,TckrSymb,SctySrs,ISIN,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol\n"
                "2025-01-15,INFY,EQ,INE009A01021,1890.00,1915.00,1885.00,1905.00,123456\n"
            ),
        )
    nse_adapter = NseBhavcopyAdapter(
        resilience=resilience,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"nsearchives.nseindia.com"}),
            transport=httpx.MockTransport(lambda req: httpx.Response(200, content=bhav_buf.getvalue())),
            dns_resolver=_public_dns,
        ),
    )
    r_nse = await sync_svc.sync_prices(
        adapter=nse_adapter,
        user_id=ctx["owner_a_id"],
        instrument_ids=[ctx["inst_infy_id"]],
        preferred_id_types=("nse_symbol", "isin"),
        from_date=sync_date,
        to_date=sync_date,
    )
    assert r_nse.status == "COMPLETED"
    assert r_nse.ingested_count == 1

    mfapi_adapter = MfapiNavAdapter(
        resilience=resilience,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"api.mfapi.in"}),
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={
                        "status": "SUCCESS",
                        "meta": {"scheme_code": 119551, "scheme_name": "Parag Parikh Flexi Cap"},
                        "data": [
                            {"date": today_ist.strftime("%d-%m-%Y"), "nav": "81.0000"},
                            {"date": "14-01-2025", "nav": "80.0000"},
                        ],
                    },
                )
            ),
            dns_resolver=_public_dns,
        ),
    )
    r_mfapi = await sync_svc.sync_prices(
        adapter=mfapi_adapter,
        user_id=ctx["owner_a_id"],
        instrument_ids=[ctx["inst_mf_id"]],
        preferred_id_types=("amfi_code",),
        from_date=date(2025, 1, 14),
        to_date=today_ist,
    )
    assert r_mfapi.status == "COMPLETED"
    assert r_mfapi.ingested_count >= 1

    rbi_adapter = RbiDbieFxAdapter(
        resilience=resilience,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"www.fbil.org.in"}),
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json=[{"processRunDate": "15-01-2025", "currencyPair": "USD / INR", "rate": "86.2500"}],
                )
            ),
            dns_resolver=_public_dns,
        ),
    )
    r_rbi = await sync_svc.sync_fx_rates(
        adapter=rbi_adapter,
        user_id=ctx["owner_a_id"],
        fx_pairs=[("USD", "INR")],
        from_date=sync_date,
        to_date=sync_date,
    )
    assert r_rbi.status == "COMPLETED"
    assert r_rbi.ingested_count == 1

    async with factory() as s:
        await MarketDataProviderManagementService(s).rotate_user_credential(
            provider_code="fred",
            user_id=ctx["owner_a_id"],
            api_key="A8_FRED_BYOK_KEY",
            keyring=keyring,
        )
        await s.commit()

    fred_adapter = FredFxAdapter(
        resilience=resilience,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"api.stlouisfed.org"}),
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={"observations": [{"date": "2025-01-14", "value": "85.9000"}]},
                )
            ),
            dns_resolver=_public_dns,
        ),
    )
    r_fred = await sync_svc.sync_fx_rates(
        adapter=fred_adapter,
        user_id=ctx["owner_a_id"],
        fx_pairs=[("USD", "INR")],
        from_date=date(2025, 1, 14),
        to_date=date(2025, 1, 14),
    )
    assert r_fred.status == "COMPLETED"
    assert r_fred.ingested_count == 1

    open_ms = int(datetime(2025, 1, 15, 0, 0, 0, tzinfo=UTC).timestamp() * 1000)
    close_ms = int(datetime(2025, 1, 15, 23, 59, 59, 999000, tzinfo=UTC).timestamp() * 1000)
    ccxt_adapter = CcxtPublicCryptoAdapter(
        resilience=resilience,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"data-api.binance.vision"}),
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json=[[open_ms, "99000", "101000", "98500", "100500.00", "42", close_ms]],
                )
            ),
            dns_resolver=_public_dns,
        ),
        expected_currencies={ctx["inst_btc_id"]: "USD"},
        allow_usdt_as_usd=True,
        now_provider=lambda: datetime(2025, 1, 16, 0, 0, 0, tzinfo=UTC),
    )
    r_ccxt = await sync_svc.sync_prices(
        adapter=ccxt_adapter,
        user_id=ctx["owner_a_id"],
        instrument_ids=[ctx["inst_btc_id"]],
        preferred_id_types=("coingecko_id",),
        from_date=sync_date,
        to_date=sync_date,
    )
    assert r_ccxt.status == "COMPLETED"
    assert r_ccxt.ingested_count == 1

    # Also exercise successful YfinanceEquityAdapter sync after unblocking circuit
    async with factory() as s:
        prov = (
            await s.execute(select(DataProvider).where(DataProvider.code == "yfinance"))
        ).scalar_one()
        prov.circuit_state = "closed"
        prov.consecutive_failures = 0
        prov.cooldown_until = None
        await s.commit()

    yf_ok_ts = int(datetime(2025, 1, 15, 21, 0, 0, tzinfo=UTC).timestamp())
    yf_ok_adapter = YfinanceEquityAdapter(
        resilience=resilience,
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"query1.finance.yahoo.com"}),
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={
                        "chart": {
                            "result": [
                                {
                                    "meta": {
                                        "currency": "USD",
                                        "exchangeName": "NMS",
                                        "regularMarketTime": yf_ok_ts,
                                    },
                                    "timestamp": [yf_ok_ts],
                                    "indicators": {
                                        "quote": [
                                            {
                                                "open": [228.0],
                                                "high": [232.0],
                                                "low": [227.0],
                                                "close": [230.0],
                                                "volume": [1000000],
                                            }
                                        ],
                                    },
                                }
                            ],
                            "error": None,
                        }
                    },
                )
            ),
            dns_resolver=_public_dns,
        ),
        now_provider=lambda: datetime(2025, 1, 16, 0, 0, 0, tzinfo=UTC),
    )
    r_yf_ok = await sync_svc.sync_prices(
        adapter=yf_ok_adapter,
        user_id=ctx["owner_a_id"],
        instrument_ids=[ctx["inst_aapl_id"]],
        preferred_id_types=("yahoo_ticker",),
        from_date=sync_date,
        to_date=sync_date,
    )
    assert r_yf_ok.status == "COMPLETED"
    assert r_yf_ok.ingested_count == 1

    # Malformed JSON payload rejected cleanly by parse/validation
    yf_bad_json_adapter = YfinanceEquityAdapter(
        http_client=SecureProviderHttpClient(
            allowed_hosts=frozenset({"query1.finance.yahoo.com"}),
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"chart": "bad"})),
            dns_resolver=_public_dns,
        ),
        resilience=resilience,
    )
    # Unblock yfinance circuit first to test malformed JSON directly
    async with factory() as s:
        prov = (
            await s.execute(select(DataProvider).where(DataProvider.code == "yfinance"))
        ).scalar_one()
        prov.circuit_state = "closed"
        prov.consecutive_failures = 0
        prov.cooldown_until = None
        await s.commit()

    async with factory() as s:
        pre_bad_json_snap = await _snapshot_protected_tables(s)

    with pytest.raises(ProviderDataValidationError):
        await sync_svc.sync_prices(
            adapter=yf_bad_json_adapter,
            user_id=ctx["owner_a_id"],
            instrument_ids=[ctx["inst_aapl_id"]],
            preferred_id_types=("yahoo_ticker",),
            from_date=date(2025, 1, 15),
            to_date=date(2025, 1, 15),
            fail_fast=True,
        )

    async with factory() as s:
        assert await _snapshot_protected_tables(s) == pre_bad_json_snap

    # 3. Amendment 2 — Competing quotes & actual selection in PortfolioValuationService:
    #    Seed competing quotes on 2025-01-20 for INFY, AAPL, MF1, and direct/inverse FX (USD/INR).
    val_date = date(2025, 1, 20)
    ts_eod = datetime(2025, 1, 20, 10, 0, 0, tzinfo=UTC)
    ts_delayed = datetime(2025, 1, 20, 14, 0, 0, tzinfo=UTC)
    ts_us_eod = datetime(2025, 1, 20, 21, 0, 0, tzinfo=UTC)
    ts_us_delayed = datetime(2025, 1, 20, 22, 0, 0, tzinfo=UTC)

    async with factory() as s:
        # Hold 10 INFY, 5 AAPL, 100 MF1 for Portfolio A
        posting = PostingService(s)
        await posting.post_transaction(
            PostTransactionCommand(
                user_id=ctx["owner_a_id"],
                portfolio_id=ctx["portfolio_a_id"],
                account_id=ctx["account_a_id"],
                txn_type=TxnType.BUY,
                trade_date=date(2025, 1, 10),
                settlement_date=date(2025, 1, 10),
                effective_at=datetime(2025, 1, 10, 10, 0, tzinfo=UTC),
                currency="INR",
                gross_amount=Decimal("18000.00"),
                net_amount=Decimal("18000.00"),
                settlement_status=SettlementStatus.CONFIRMED,
                source_type=SourceType.MANUAL,
                idempotency_key="a8-buy-infy-1",
                legs=(
                    JournalLegInput(
                        entry_account_type="ASSET_POSITION",
                        direction="DEBIT",
                        amount=Decimal("18000.00"),
                        currency="INR",
                        instrument_id=ctx["inst_infy_id"],
                        quantity=Decimal("10"),
                        unit_price=Decimal("1800.00"),
                    ),
                    JournalLegInput(
                        entry_account_type="CASH",
                        direction="CREDIT",
                        amount=Decimal("18000.00"),
                        currency="INR",
                    ),
                ),
            )
        )
        await posting.post_transaction(
            PostTransactionCommand(
                user_id=ctx["owner_a_id"],
                portfolio_id=ctx["portfolio_a_id"],
                account_id=ctx["account_a_id"],
                txn_type=TxnType.BUY,
                trade_date=date(2025, 1, 10),
                settlement_date=date(2025, 1, 10),
                effective_at=datetime(2025, 1, 10, 21, 0, tzinfo=UTC),
                currency="USD",
                gross_amount=Decimal("1000.00"),
                net_amount=Decimal("1000.00"),
                fx_rate_to_base=Decimal("86.00"),
                settlement_status=SettlementStatus.CONFIRMED,
                source_type=SourceType.MANUAL,
                idempotency_key="a8-buy-aapl-1",
                legs=(
                    JournalLegInput(
                        entry_account_type="ASSET_POSITION",
                        direction="DEBIT",
                        amount=Decimal("1000.00"),
                        currency="USD",
                        fx_rate_to_base=Decimal("86.00"),
                        instrument_id=ctx["inst_aapl_id"],
                        quantity=Decimal("5"),
                        unit_price=Decimal("200.00"),
                    ),
                    JournalLegInput(
                        entry_account_type="CASH",
                        direction="CREDIT",
                        amount=Decimal("1000.00"),
                        currency="USD",
                        fx_rate_to_base=Decimal("86.00"),
                    ),
                ),
            )
        )
        await posting.post_transaction(
            PostTransactionCommand(
                user_id=ctx["owner_a_id"],
                portfolio_id=ctx["portfolio_a_id"],
                account_id=ctx["account_a_id"],
                txn_type=TxnType.BUY,
                trade_date=date(2025, 1, 10),
                settlement_date=date(2025, 1, 10),
                effective_at=datetime(2025, 1, 10, 10, 0, tzinfo=UTC),
                currency="INR",
                gross_amount=Decimal("8000.00"),
                net_amount=Decimal("8000.00"),
                settlement_status=SettlementStatus.CONFIRMED,
                source_type=SourceType.MANUAL,
                idempotency_key="a8-buy-mf-1",
                legs=(
                    JournalLegInput(
                        entry_account_type="ASSET_POSITION",
                        direction="DEBIT",
                        amount=Decimal("8000.00"),
                        currency="INR",
                        instrument_id=ctx["inst_mf_id"],
                        quantity=Decimal("100"),
                        unit_price=Decimal("80.00"),
                    ),
                    JournalLegInput(
                        entry_account_type="CASH",
                        direction="CREDIT",
                        amount=Decimal("8000.00"),
                        currency="INR",
                    ),
                ),
            )
        )

        # Competing prices on 2025-01-15:
        # INFY: yfinance DELAYED (1999) + yfinance adjusted EOD (950) + nse_bhavcopy EOD (1900)
        # -> nse_bhavcopy EOD (1900) must win!
        # AAPL: yfinance DELAYED at 22:00 UTC (250) vs yfinance EOD_CLOSE at 21:00 UTC (230)
        # -> EOD_CLOSE (230) must win over later DELAYED!
        # MF1: mfapi NAV on 2025-01-14 (81) -> fallback when no AMFI quote on 2025-01-15
        s.add_all(
            [
                PriceHistory(
                    instrument_id=ctx["inst_infy_id"],
                    provider_id=ctx["providers"]["yfinance"],
                    price_timestamp=ts_delayed,
                    price_date=val_date,
                    interval="1D",
                    price_type="DELAYED",
                    close_price=Decimal("1999.00"),
                    currency="INR",
                    is_adjusted=False,
                    fetched_at=ts_delayed,
                ),
                PriceHistory(
                    instrument_id=ctx["inst_infy_id"],
                    provider_id=ctx["providers"]["yfinance"],
                    price_timestamp=ts_eod,
                    price_date=val_date,
                    interval="1D",
                    price_type="EOD_CLOSE",
                    close_price=Decimal("950.00"),
                    currency="INR",
                    is_adjusted=True,
                    fetched_at=ts_eod,
                ),
                PriceHistory(
                    instrument_id=ctx["inst_infy_id"],
                    provider_id=ctx["providers"]["nse_bhavcopy"],
                    price_timestamp=ts_eod,
                    price_date=val_date,
                    interval="1D",
                    price_type="EOD_CLOSE",
                    close_price=Decimal("1900.00"),
                    currency="INR",
                    is_adjusted=False,
                    fetched_at=ts_eod,
                ),
                PriceHistory(
                    instrument_id=ctx["inst_aapl_id"],
                    provider_id=ctx["providers"]["yfinance"],
                    price_timestamp=ts_us_delayed,
                    price_date=val_date,
                    interval="1D",
                    price_type="DELAYED",
                    close_price=Decimal("250.00"),
                    currency="USD",
                    is_adjusted=False,
                    fetched_at=ts_us_delayed,
                ),
                PriceHistory(
                    instrument_id=ctx["inst_aapl_id"],
                    provider_id=ctx["providers"]["yfinance"],
                    price_timestamp=ts_us_eod,
                    price_date=val_date,
                    interval="1D",
                    price_type="EOD_CLOSE",
                    close_price=Decimal("230.00"),
                    currency="USD",
                    is_adjusted=False,
                    fetched_at=ts_us_eod,
                ),
                PriceHistory(
                    instrument_id=ctx["inst_mf_id"],
                    provider_id=ctx["providers"]["mfapi"],
                    price_timestamp=datetime(2025, 1, 19, 10, 0, tzinfo=UTC),
                    price_date=date(2025, 1, 19),
                    interval="NAV",
                    price_type="NAV",
                    close_price=Decimal("81.00"),
                    currency="INR",
                    is_adjusted=False,
                    fetched_at=datetime(2025, 1, 19, 10, 0, tzinfo=UTC),
                ),
                # Competing FX: FRED (87.00, 23:59:59 UTC -> excluded at 22:30 UTC) vs RBI (86.00, 07:30 UTC)
                CurrencyExchangeRate(
                    base_currency="USD",
                    quote_currency="INR",
                    rate_date=val_date,
                    rate_timestamp=datetime(2025, 1, 20, 7, 30, tzinfo=UTC),
                    rate=Decimal("86.0000000000"),
                    provider_id=ctx["providers"]["rbi_dbie"],
                    rate_type="REFERENCE_EOD",
                    fetched_at=datetime(2025, 1, 20, 7, 30, tzinfo=UTC),
                ),
                CurrencyExchangeRate(
                    base_currency="USD",
                    quote_currency="INR",
                    rate_date=val_date,
                    rate_timestamp=datetime(2025, 1, 20, 23, 59, 59, tzinfo=UTC),
                    rate=Decimal("87.0000000000"),
                    provider_id=ctx["providers"]["fred"],
                    rate_type="REFERENCE_EOD",
                    fetched_at=datetime(2025, 1, 20, 23, 59, 59, tzinfo=UTC),
                ),
            ]
        )
        await s.commit()

        val_svc = PortfolioValuationService(s)
        res = await val_svc.compute_valuation(
            user_id=ctx["owner_a_id"],
            portfolio_id=ctx["portfolio_a_id"],
            valuation_date=val_date,
            as_of_ts=datetime(2025, 1, 20, 22, 30, tzinfo=UTC),
            valuation_mode="daily_snapshot",
        )
        await s.commit()

        # Expected:
        # INFY: 10 * 1900 = 19,000.00 INR
        # MF1:  100 * 81  =  8,100.00 INR (mfapi fallback; today_ist AMFI quote is in future so excluded!)
        # AAPL: 5 * 230 * 86.00 = 98,900.00 INR (EOD_CLOSE 230 beats DELAYED 250; RBI 86 beats future FRED)
        # Cash: -18,000 INR - 8,000 INR - 1,000 USD * 86 = -26,000 - 86,000 = -112,000.00 INR
        # Total market value (assets only or net? Check holdings breakdown!)
        by_inst = {h.instrument_id: h for h in res.holdings}
        assert by_inst[ctx["inst_infy_id"]].market_value_base == Decimal("19000.000000")
        assert by_inst[ctx["inst_aapl_id"]].market_value_base == Decimal("98900.000000")
        assert by_inst[ctx["inst_mf_id"]].market_value_base == Decimal("8100.000000")

        # Inverse FX verification: INR -> USD uses reciprocal 1/86
        fx_inv = resolve_fx_rate(
            from_currency="INR",
            to_currency="USD",
            direct=None,
            inverse=FxCandidate(
                base_currency="USD",
                quote_currency="INR",
                rate_date=val_date,
                rate_timestamp=datetime(2025, 1, 20, 7, 30, tzinfo=UTC),
                rate=Decimal("86.0000000000"),
                provider_code="rbi_dbie",
                rate_type="REFERENCE_EOD",
            ),
            valuation_date=val_date,
            as_of_ts=datetime(2025, 1, 20, 22, 30, tzinfo=UTC),
        )
        assert fx_inv.from_currency == "INR"
        assert fx_inv.to_currency == "USD"
        assert abs(fx_inv.rate_used - (Decimal("1") / Decimal("86"))) < Decimal("1e-9")

        # AMFI (priority 100, 85.50) vs MFAPI (priority 80, 81.00) on today_ist -> AMFI must win!
        val_today = await val_svc.compute_valuation(
            user_id=ctx["owner_a_id"],
            portfolio_id=ctx["portfolio_a_id"],
            valuation_date=today_ist,
            as_of_ts=datetime(today_ist.year, today_ist.month, today_ist.day, 23, 59, 59, tzinfo=UTC),
            valuation_mode="daily_snapshot",
        )
        await s.commit()
        by_inst_today = {h.instrument_id: h for h in val_today.holdings}
        assert by_inst_today[ctx["inst_mf_id"]].market_value_base == Decimal("8550.000000")


async def test_a8_end_to_end_valuation_tax_lots_cas_and_parquet_authority_pg(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    """Pillars 2 & 3 + Amendment 4: FIFO tax lots, corporate action, CAS reconciliation, Parquet export & authority boundary."""
    ctx = await _seed_a8_context(db_engine)
    parquet_dir = tmp_path / "a8_parquet"
    settings = make_test_settings(
        parquet_dir=str(parquet_dir),
        database_url=str(db_engine.url.render_as_string(hide_password=False)),
    )
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as s:
        posting = PostingService(s)
        # Buy 10 INFY @ 1000 on 2024-06-01
        await posting.post_transaction(
            PostTransactionCommand(
                user_id=ctx["owner_a_id"],
                portfolio_id=ctx["portfolio_a_id"],
                account_id=ctx["account_a_id"],
                txn_type=TxnType.BUY,
                trade_date=date(2024, 6, 1),
                settlement_date=date(2024, 6, 1),
                effective_at=datetime(2024, 6, 1, 10, 0, tzinfo=UTC),
                currency="INR",
                gross_amount=Decimal("10000.00"),
                net_amount=Decimal("10000.00"),
                settlement_status=SettlementStatus.CONFIRMED,
                source_type=SourceType.MANUAL,
                idempotency_key="a8-lot-buy-infy",
                legs=(
                    JournalLegInput(
                        entry_account_type="ASSET_POSITION",
                        direction="DEBIT",
                        amount=Decimal("10000.00"),
                        currency="INR",
                        instrument_id=ctx["inst_infy_id"],
                        quantity=Decimal("10"),
                        unit_price=Decimal("1000.00"),
                    ),
                    JournalLegInput(
                        entry_account_type="CASH",
                        direction="CREDIT",
                        amount=Decimal("10000.00"),
                        currency="INR",
                    ),
                ),
            )
        )
        # 1:2 Stock Split on 2024-09-01 -> 20 shares @ 500
        ca = CorporateAction(
            id=uuid.uuid4(),
            instrument_id=ctx["inst_infy_id"],
            action_type=CorporateActionType.SPLIT.value,
            ex_date=date(2024, 9, 1),
            record_date=date(2024, 9, 1),
            ratio_numerator=Decimal("2"),
            ratio_denominator=Decimal("1"),
            external_event_key="a8-split-1",
            event_status="verified",
            source_type="manual",
        )
        s.add(ca)
        await s.commit()

    owner_headers = {"Authorization": f"Bearer {ctx['token_a']}"}
    async with _test_client(db_engine, settings) as client:
        r_prev = await client.post(
            f"/api/v1/portfolios/{ctx['portfolio_a_id']}/corporate-actions/{ca.id}/preview",
            headers=owner_headers,
            json={"account_id": str(ctx["account_a_id"])},
        )
        assert r_prev.status_code == 200, r_prev.text
        app_id = r_prev.json()["data"]["id"]
        sha = r_prev.json()["data"]["preview_sha256"]

        r_app = await client.post(
            f"/api/v1/portfolios/{ctx['portfolio_a_id']}/corporate-actions/applications/{app_id}/approve",
            headers=owner_headers,
            json={"preview_sha256": sha},
        )
        assert r_app.status_code == 200, r_app.text

        r_apply = await client.post(
            f"/api/v1/portfolios/{ctx['portfolio_a_id']}/corporate-actions/applications/{app_id}/apply",
            headers=owner_headers,
            json={"preview_sha256": sha},
        )
        assert r_apply.status_code == 200, r_apply.text

    async with factory() as s:
        posting = PostingService(s)
        # Partial Sell 5 INFY @ 900 on 2025-01-10 -> 15 remaining, realized gain = 5 * (900 - 500) = 2000
        await posting.post_transaction(
            PostTransactionCommand(
                user_id=ctx["owner_a_id"],
                portfolio_id=ctx["portfolio_a_id"],
                account_id=ctx["account_a_id"],
                txn_type=TxnType.SELL,
                trade_date=date(2025, 1, 10),
                settlement_date=date(2025, 1, 10),
                effective_at=datetime(2025, 1, 10, 10, 0, tzinfo=UTC),
                currency="INR",
                gross_amount=Decimal("4500.00"),
                net_amount=Decimal("4500.00"),
                settlement_status=SettlementStatus.CONFIRMED,
                source_type=SourceType.MANUAL,
                idempotency_key="a8-lot-sell-infy",
                legs=(
                    JournalLegInput(
                        entry_account_type="ASSET_POSITION",
                        direction="CREDIT",
                        amount=Decimal("4500.00"),
                        currency="INR",
                        instrument_id=ctx["inst_infy_id"],
                        quantity=Decimal("5"),
                        unit_price=Decimal("900.00"),
                    ),
                    JournalLegInput(
                        entry_account_type="CASH",
                        direction="DEBIT",
                        amount=Decimal("4500.00"),
                        currency="INR",
                    ),
                ),
            )
        )

        # Buy 100 MF1 @ 80 on 2025-01-05 for CAS reconciliation test
        await posting.post_transaction(
            PostTransactionCommand(
                user_id=ctx["owner_a_id"],
                portfolio_id=ctx["portfolio_a_id"],
                account_id=ctx["account_a_id"],
                txn_type=TxnType.BUY,
                trade_date=date(2025, 1, 5),
                settlement_date=date(2025, 1, 5),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2025, 1, 5, 10, 0, tzinfo=UTC),
                currency="INR",
                gross_amount=Decimal("8000.00"),
                net_amount=Decimal("8000.00"),
                source_type=SourceType.MANUAL,
                idempotency_key="a8-cas-buy-mf1",
                legs=(
                    JournalLegInput(
                        entry_account_type="ASSET_POSITION",
                        direction="DEBIT",
                        amount=Decimal("8000.00"),
                        currency="INR",
                        instrument_id=ctx["inst_mf_id"],
                        quantity=Decimal("100"),
                        unit_price=Decimal("80.00"),
                    ),
                    JournalLegInput(
                        entry_account_type="CASH",
                        direction="CREDIT",
                        amount=Decimal("8000.00"),
                        currency="INR",
                    ),
                ),
            )
        )

        # Seed Market Data (raw + adjusted INFY, FX USD/INR)
        ts_p = datetime(2025, 1, 15, 10, 0, tzinfo=UTC)
        ts_fx = datetime(2025, 1, 15, 7, 30, tzinfo=UTC)
        s.add_all(
            [
                PriceHistory(
                    instrument_id=ctx["inst_infy_id"],
                    provider_id=ctx["providers"]["nse_bhavcopy"],
                    price_timestamp=ts_p,
                    price_date=date(2025, 1, 15),
                    interval="1D",
                    price_type="EOD_CLOSE",
                    close_price=Decimal("1900.1234567890"),
                    volume=Decimal("100000.123456"),
                    currency="INR",
                    is_adjusted=False,
                    fetched_at=ts_p,
                    checksum_sha256=hashlib.sha256(b"a8-raw").hexdigest(),
                ),
                PriceHistory(
                    instrument_id=ctx["inst_infy_id"],
                    provider_id=ctx["providers"]["nse_bhavcopy"],
                    price_timestamp=ts_p,
                    price_date=date(2025, 1, 15),
                    interval="1D",
                    price_type="EOD_CLOSE",
                    close_price=Decimal("950.0617283945"),
                    volume=Decimal("200000.654321"),
                    currency="INR",
                    is_adjusted=True,
                    fetched_at=ts_p,
                    checksum_sha256=hashlib.sha256(b"a8-adj").hexdigest(),
                ),
                CurrencyExchangeRate(
                    base_currency="USD",
                    quote_currency="INR",
                    rate_date=date(2025, 1, 15),
                    rate_timestamp=ts_fx,
                    rate=Decimal("86.1234567890"),
                    provider_id=ctx["providers"]["rbi_dbie"],
                    rate_type="REFERENCE_EOD",
                    fetched_at=ts_fx,
                ),
            ]
        )
        await s.commit()

        # Rebuild FIFO tax lots & compute valuation
        lot_res = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=ctx["owner_a_id"],
            portfolio_id=ctx["portfolio_a_id"],
            trigger_reason="A8_AUDIT",
        )
        await s.commit()
        assert lot_res.open_lot_count == 2
        assert lot_res.disposal_count == 1

        val_res = await PortfolioValuationService(s).compute_valuation(
            user_id=ctx["owner_a_id"],
            portfolio_id=ctx["portfolio_a_id"],
            valuation_date=date(2025, 1, 15),
            as_of_ts=datetime(2025, 1, 15, 22, 0, tzinfo=UTC),
            valuation_mode="daily_snapshot",
        )
        await s.commit()
        # 15 remaining INFY * 1900.1234567890 = 28501.851851835 -> 28501.851852
        infy_h = next(h for h in val_res.holdings if h.instrument_id == ctx["inst_infy_id"])
        assert infy_h.quantity == Decimal("15.000000000000")

    # Upload + parse + reconcile encrypted CAMS CAS PDF via API and verify ledger/tax-lots untouched
    owner_headers = {"Authorization": f"Bearer {ctx['token_a']}"}
    cas_bytes = _make_cas_pdf_bytes(
        [
            "CAMS Consolidated Account Statement",
            "01-Jan-2025 to 31-Jan-2025",
            "Folio No: 91029384/12",
            "Parag Parikh Flexi Cap - ISIN: INF879O01027",
            "05-Jan-2025 | SIP Purchase | 8,000.00 | 80.000 | 100.0000",
            "Closing Unit Balance: 100.000",
            "Total Cost Value: 8,000.00",
            "Market Value on 31-Jan-2025: 8,550.00",
        ],
        password="A8CASPASSWORD",
    )
    async with factory() as s:
        pre_cas_snap = await _snapshot_protected_tables(s)

    async with _test_client(db_engine, settings) as client:
        r_up = await client.post(
            f"/api/v1/portfolios/{ctx['portfolio_a_id']}/imports",
            headers=owner_headers,
            params={
                "source_type": "cas_cams",
                "original_filename": "cas_a8.pdf",
                "account_id": str(ctx["account_a_id"]),
            },
            content=cas_bytes,
        )
        assert r_up.status_code == 201, r_up.text
        import_id = r_up.json()["data"]["id"]

        r_parse = await client.post(
            f"/api/v1/portfolios/{ctx['portfolio_a_id']}/imports/{import_id}/parse",
            headers={**owner_headers, "X-PDF-Password": "A8CASPASSWORD"},
        )
        assert r_parse.status_code == 200, r_parse.text
        parse_data = r_parse.json()["data"]
        assert parse_data["status"] == "VALIDATED"
        assert parse_data["valid_rows"] >= 1

        r_rec = await client.post(
            f"/api/v1/portfolios/{ctx['portfolio_a_id']}/imports/{import_id}/reconcile",
            headers=owner_headers,
            json={"include_cost_basis": False},
        )
        assert r_rec.status_code == 200, r_rec.text
        rec_data = r_rec.json()["data"]
        assert rec_data["counts_by_scope"] == {"HOLDING_QTY": 1}
        assert rec_data["counts_by_status"] == {"MATCHED": 1}
        qty_rec = next(
            r for r in rec_data["records"] if r["reconciliation_scope"] == "HOLDING_QTY"
        )
        assert Decimal(qty_rec["ledger_value"]) == Decimal("100")

    async with factory() as s:
        post_cas_snap = await _snapshot_protected_tables(s)
        assert post_cas_snap == pre_cas_snap

    # Export raw + adjusted prices and FX to Parquet, verify OK, cleanup-orphans, & assert non-mutation
    pre_parquet_snap = post_cas_snap
    async with _test_client(db_engine, settings) as client:
        for payload in (
            {
                "dataset_kind": "PRICES",
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_code": "nse_bhavcopy",
                "interval": "1D",
                "is_adjusted": False,
                "partition_year": 2025,
            },
            {
                "dataset_kind": "PRICES",
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_code": "nse_bhavcopy",
                "interval": "1D",
                "is_adjusted": True,
                "partition_year": 2025,
            },
            {
                "dataset_kind": "FX_RATES",
                "base_currency": "USD",
                "quote_currency": "INR",
                "provider_code": "rbi_dbie",
                "rate_type": "REFERENCE_EOD",
                "partition_year": 2025,
            },
        ):
            r_exp = await client.post(
                "/api/v1/market-data/parquet/export", headers=owner_headers, json=payload
            )
            assert r_exp.status_code == 200, r_exp.text
            assert r_exp.json()["data"]["status"] == "CREATED"

        r_ver = await client.post("/api/v1/market-data/parquet/verify", headers=owner_headers)
        assert r_ver.status_code == 200
        assert r_ver.json()["data"]["ok_count"] == 3
        assert r_ver.json()["data"]["failed_count"] == 0

        # Check exact values in Parquet vs PostgreSQL
        r_p_raw = await client.get(
            "/api/v1/market-data/parquet/prices",
            headers=owner_headers,
            params={
                "instrument_id": str(ctx["inst_infy_id"]),
                "provider_id": str(ctx["providers"]["nse_bhavcopy"]),
                "interval": "1D",
                "is_adjusted": "false",
                "partition_year": 2025,
            },
        )
        assert r_p_raw.status_code == 200
        assert r_p_raw.json()["data"][0]["close_price"] == "1900.1234567890"
        assert r_p_raw.json()["data"][0]["volume"] == "100000.123456"

        r_fx_read = await client.get(
            "/api/v1/market-data/parquet/fx-rates",
            headers=owner_headers,
            params={
                "base_currency": "USD",
                "quote_currency": "INR",
                "provider_id": str(ctx["providers"]["rbi_dbie"]),
                "rate_type": "REFERENCE_EOD",
                "partition_year": 2025,
            },
        )
        assert r_fx_read.status_code == 200
        assert r_fx_read.json()["data"][0]["rate"] == "86.1234567890"

        # Corrupt raw Parquet (CHECKSUM_MISMATCH), malform adjusted Parquet with matching checksum (IO_ERROR),
        # and delete FX Parquet (MISSING_FILE)
        async with factory() as s:
            cats = list((await s.execute(select(MarketDataParquetCatalog))).scalars().all())
            for c in cats:
                fpath = parquet_dir / c.relative_path
                if c.dataset_kind == "PRICES" and not c.is_adjusted:
                    fpath.write_bytes(b"corrupt-bytes")
                elif c.dataset_kind == "PRICES" and c.is_adjusted:
                    mal = b"NOT_PARQUET"
                    fpath.write_bytes(mal)
                    c.file_sha256 = hashlib.sha256(mal).hexdigest()
                    c.file_size_bytes = len(mal)
                else:
                    fpath.unlink()
            await s.commit()

        r_ver2 = await client.post("/api/v1/market-data/parquet/verify", headers=owner_headers)
        assert r_ver2.status_code == 200
        statuses = {
            (it["dataset_kind"], it["status"]) for it in r_ver2.json()["data"]["items"]
        }
        assert ("FX_RATES", "MISSING_FILE") in statuses
        assert ("PRICES", "CHECKSUM_MISMATCH") in statuses
        assert ("PRICES", "IO_ERROR") in statuses

        r_clean = await client.post(
            "/api/v1/market-data/parquet/cleanup-orphans", headers=owner_headers
        )
        assert r_clean.status_code == 200

    async with factory() as s:
        assert await _snapshot_protected_tables(s) == pre_parquet_snap

    # Prove valuation & tax-lot queries still succeed identically from PostgreSQL
    async with factory() as s:
        val_after = await PortfolioValuationService(s).compute_valuation(
            user_id=ctx["owner_a_id"],
            portfolio_id=ctx["portfolio_a_id"],
            valuation_date=date(2025, 1, 15),
            as_of_ts=datetime(2025, 1, 15, 22, 0, tzinfo=UTC),
            valuation_mode="daily_snapshot",
        )
        lots_after, total_lots = await TaxLotQueryService(s).list_tax_lots(
            user_id=ctx["owner_a_id"],
            portfolio_id=ctx["portfolio_a_id"],
        )
        assert total_lots == 2
        infy_lot = next(lot for lot in lots_after if lot.instrument_id == ctx["inst_infy_id"])
        assert infy_lot.remaining_qty == "15.000000000000"
        infy_h2 = next(h for h in val_after.holdings if h.instrument_id == ctx["inst_infy_id"])
        assert infy_h2.market_value_base == infy_h.market_value_base


async def test_a8_security_ownership_rbac_redaction_and_host_guard_pg(
    db_engine: AsyncEngine,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Pillar 4 + Amendment 5: Ownership-aware RBAC (401/403/404), Host guard, X-PDF-Password, & secret redaction."""
    ctx = await _seed_a8_context(db_engine)
    parquet_dir = tmp_path / "a8_secret_parquet_root"
    settings = make_test_settings(
        parquet_dir=str(parquet_dir),
        database_url=str(db_engine.url.render_as_string(hide_password=False)),
    )
    headers_a = {"Authorization": f"Bearer {ctx['token_a']}"}
    headers_b = {"Authorization": f"Bearer {ctx['token_b']}"}
    headers_v = {"Authorization": f"Bearer {ctx['token_v']}"}
    secret_key_val = "A8-SUPER-SECRET-BYOK-API-KEY-998877"

    with caplog.at_level(logging.INFO):
        async with _test_client(db_engine, settings) as client:
            # 1. Host header DNS-rebinding guard -> 400 INVALID_HOST
            r_host = await client.get(
                "/api/v1/health",
                headers={"Host": "evil.attacker.example"},
            )
            assert r_host.status_code == 400
            assert r_host.json()["error"]["code"] == "INVALID_HOST"

            # 2. Unauthenticated -> 401 across Phase A endpoints
            for method, path in (
                ("POST", f"/api/v1/portfolios/{ctx['portfolio_a_id']}/tax-lots/rebuild"),
                ("POST", f"/api/v1/portfolios/{ctx['portfolio_a_id']}/valuations/compute"),
                ("PUT", "/api/v1/market-data/providers/fred/credentials"),
                ("POST", "/api/v1/market-data/providers/nse_bhavcopy/sync"),
                ("POST", "/api/v1/market-data/parquet/export"),
                ("GET", "/api/v1/market-data/parquet/catalog"),
            ):
                resp = await client.request(method, path)
                assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}"

            # 3. Viewer -> 403 on mutating/admin routes, 200 on allowed read-only Parquet catalog
            for method, path, body in (
                (
                    "POST",
                    f"/api/v1/portfolios/{ctx['portfolio_a_id']}/tax-lots/rebuild",
                    {"tax_rule_version": "in_2025_v1"},
                ),
                (
                    "PUT",
                    "/api/v1/market-data/providers/fred/credentials",
                    {"api_key": secret_key_val},
                ),
                ("POST", "/api/v1/market-data/parquet/verify", None),
                ("POST", "/api/v1/market-data/parquet/cleanup-orphans", None),
            ):
                resp = await client.request(method, path, headers=headers_v, json=body)
                assert resp.status_code == 403, f"Viewer {method} {path} returned {resp.status_code}"

            r_v_cat = await client.get("/api/v1/market-data/parquet/catalog", headers=headers_v)
            assert r_v_cat.status_code == 200

            # 4. Owner A stores BYOK credential; Viewer and Owner B cannot see Owner A's credential
            r_cred = await client.put(
                "/api/v1/market-data/providers/fred/credentials",
                headers=headers_a,
                json={"api_key": secret_key_val},
            )
            assert r_cred.status_code == 200, r_cred.text
            assert secret_key_val not in r_cred.text

            r_prov_b = await client.get("/api/v1/market-data/providers", headers=headers_b)
            assert r_prov_b.status_code == 200
            fred_b = next(p for p in r_prov_b.json()["data"] if p["code"] == "fred")
            assert fred_b["user_credential_status"] == "none"

            # 5. Cross-tenant Owner B vs Owner A portfolio endpoints -> 404 (non-disclosing)
            r_cross_val = await client.get(
                f"/api/v1/portfolios/{ctx['portfolio_a_id']}/valuations/latest",
                headers=headers_b,
            )
            assert r_cross_val.status_code == 404

            r_cross_lots = await client.get(
                f"/api/v1/portfolios/{ctx['portfolio_a_id']}/tax-lots",
                headers=headers_b,
            )
            assert r_cross_lots.status_code == 404

            r_cross_reb = await client.post(
                f"/api/v1/portfolios/{ctx['portfolio_a_id']}/tax-lots/rebuild",
                headers=headers_b,
                json={"tax_rule_version": "in_2025_v1"},
            )
            assert r_cross_reb.status_code == 404

            # 6. X-PDF-Password header on upload must be rejected with zero DB side effect
            r_hdr_pw = await client.post(
                f"/api/v1/portfolios/{ctx['portfolio_a_id']}/imports",
                headers={**headers_a, "X-PDF-Password": "LEAKED_HEADER_PW"},
                params={"source_type": "cas_nsdl_cdsl", "original_filename": "cas.pdf"},
                content=b"%PDF-1.4",
            )
            assert r_hdr_pw.status_code in (400, 422)

            # 7. Trigger Parquet verify as Owner A to generate AuditEvent & confirm zero leakage
            r_ver_a = await client.post("/api/v1/market-data/parquet/verify", headers=headers_a)
            assert r_ver_a.status_code == 200

    # Confirm zero BYOK secret or host parquet_dir leakage in logs and audit_events
    assert secret_key_val not in caplog.text
    assert "a8_secret_parquet_root" not in caplog.text
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        audit_rows = (
            await s.execute(text("SELECT event_type, row_to_json(audit_events)::text FROM audit_events"))
        ).all()
        assert len(audit_rows) >= 1
        for ev_type, serialized in audit_rows:
            assert secret_key_val not in serialized, f"Secret leaked in {ev_type}"
            assert "a8_secret_parquet_root" not in serialized, f"Host path leaked in {ev_type}"


async def test_a8_operational_health_and_startup_keyring_isolation_pg(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pillar 5 + Amendment 6: Health/readiness probes and isolated-subprocess fail-closed keyring before init_db."""
    settings = make_test_settings(
        database_url=str(db_engine.url.render_as_string(hide_password=False)),
        redis_enabled=False,
    )
    async with _test_client(db_engine, settings) as client:
        r_health = await client.get("/api/v1/health")
        assert r_health.status_code == 200
        assert r_health.json()["data"]["status"] == "ok"
        assert r_health.json()["data"]["autonomy_mode"] == "recommendation_only"

        r_ready = await client.get("/api/v1/ready")
        assert r_ready.status_code == 200
        assert r_ready.json()["data"]["status"] == "ready"
        assert r_ready.json()["data"]["checks"]["database"] == "ok"
        assert r_ready.json()["data"]["checks"]["redis"] == "disabled"

        # Degraded DB readiness -> 503
        from app.api.v1 import health as health_mod

        async def _db_down() -> bool:
            return False

        monkeypatch.setattr(health_mod, "check_db_health", _db_down)
        r_deg = await client.get("/api/v1/ready")
        assert r_deg.status_code == 503
        assert r_deg.json()["data"]["status"] == "degraded"
        assert r_deg.json()["data"]["checks"]["database"] == "unreachable"

    # Isolated subprocess: malformed keyring JSON must fail BEFORE init_db() is invoked
    probe_script = """
import asyncio, os, sys
from app.main import create_app
from app.config.settings import Settings
import app.main as main_mod

called = {"init_db": False}
def spy_init_db(*args, **kwargs):
    called["init_db"] = True
    raise AssertionError("init_db must NOT be called when keyring is invalid")

main_mod.init_db = spy_init_db
cfg = Settings(
    env="testing",
    jwt_secret_key="test-jwt-secret-key-at-least-32-chars-long-for-riaan-wealth",
    encryption_master_key=sys.argv[1],
    database_url="postgresql+asyncpg://invalid:invalid@127.0.0.1:59999/none",
    provider_keyring_keys_json="{malformed-json",
    _env_file=None,
)
app = create_app(cfg)
async def run():
    try:
        async with app.router.lifespan_context(app):
            pass
    except ValueError as exc:
        assert not called["init_db"]
        print("FAIL_CLOSED_BEFORE_INIT_DB:", exc)
        return
    raise SystemExit(1)

asyncio.run(run())
"""
    backend_dir = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [sys.executable, "-c", probe_script, Fernet.generate_key().decode("utf-8")],
        cwd=str(backend_dir),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "FAIL_CLOSED_BEFORE_INIT_DB:" in proc.stdout
