"""PostgreSQL 18 integration tests for Stage 4 Market Data & Valuation APIs."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from app.core.security import create_access_token, hash_password
from app.db.models.accounting import AssetCategory, FinancialInstrument
from app.db.models.user import AuthSession, User
from app.main import create_app
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import TEST_JWT_SECRET, make_test_settings

pytestmark = pytest.mark.integration

_PREFIX = "/api/v1"


async def _seed_market_and_users(
    engine: AsyncEngine,
) -> tuple[dict[str, str], dict[str, str], UUID, UUID]:
    """Reset DB and return owner/viewer headers plus INFY (INR) and AAPL (USD) instrument IDs."""
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    owner_id, viewer_id = uuid4(), uuid4()
    owner_sess, viewer_sess = uuid4(), uuid4()
    infy_id, aapl_id = uuid4(), uuid4()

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
            pw = hash_password("StrongPass123!")
            session.add_all(
                [
                    User(
                        id=owner_id,
                        email="owner@riaan.local",
                        display_name="Owner",
                        password_hash=pw,
                        role="owner",
                        is_active=True,
                    ),
                    User(
                        id=viewer_id,
                        email="viewer@riaan.local",
                        display_name="Viewer",
                        password_hash=pw,
                        role="viewer",
                        is_active=True,
                    ),
                ]
            )
            await session.flush()
            exp = datetime(2030, 1, 1, tzinfo=timezone.utc)
            session.add_all(
                [
                    AuthSession(
                        id=owner_sess,
                        user_id=owner_id,
                        refresh_token_hash="a" * 64,
                        expires_at=exp,
                    ),
                    AuthSession(
                        id=viewer_sess,
                        user_id=viewer_id,
                        refresh_token_hash="b" * 64,
                        expires_at=exp,
                    ),
                ]
            )
            in_eq = (
                await session.execute(
                    select(AssetCategory).where(AssetCategory.code == "IN_EQUITY")
                )
            ).scalar_one()
            gl_eq = (
                await session.execute(
                    select(AssetCategory).where(AssetCategory.code == "GLOBAL_EQUITY")
                )
            ).scalar_one()
            session.add_all(
                [
                    FinancialInstrument(
                        id=infy_id,
                        category_id=in_eq.id,
                        canonical_symbol="INFY",
                        name="Infosys Ltd",
                        exchange_code="NSE",
                        currency="INR",
                        allows_fractional=False,
                        quantity_scale=0,
                        valuation_basis="market_close",
                        allows_short=False,
                    ),
                    FinancialInstrument(
                        id=aapl_id,
                        category_id=gl_eq.id,
                        canonical_symbol="AAPL",
                        name="Apple Inc",
                        exchange_code="NASDAQ",
                        currency="USD",
                        allows_fractional=True,
                        quantity_scale=4,
                        valuation_basis="market_close",
                        allows_short=False,
                    ),
                ]
            )

    owner_tok, _ = create_access_token(
        user_id=owner_id, session_id=owner_sess, role="owner", secret_key=TEST_JWT_SECRET
    )
    viewer_tok, _ = create_access_token(
        user_id=viewer_id, session_id=viewer_sess, role="viewer", secret_key=TEST_JWT_SECRET
    )
    return (
        {"Authorization": f"Bearer {owner_tok}"},
        {"Authorization": f"Bearer {viewer_tok}"},
        infy_id,
        aapl_id,
    )


async def test_market_data_and_valuation_api_end_to_end_and_security(
    db_engine: AsyncEngine,
) -> None:
    owner_hdr, viewer_hdr, infy_id, aapl_id = await _seed_market_and_users(db_engine)
    app = create_app(settings=make_test_settings())

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # 1. Create portfolio + account, deposit INR 100,000, buy 10 INFY @ 1500 INR and 2 AAPL @ 150 USD (FX 80).
            p_resp = await client.post(
                f"{_PREFIX}/portfolios",
                headers=owner_hdr,
                json={"name": "Stage4ValPort", "base_currency": "INR", "is_default": True},
            )
            assert p_resp.status_code == 201
            portfolio_id = p_resp.json()["data"]["id"]

            a_resp = await client.post(
                f"{_PREFIX}/portfolios/{portfolio_id}/accounts",
                headers=owner_hdr,
                json={
                    "account_type": "demat_equity",
                    "institution_name": "GlobalBroker",
                    "label": "Main Brokerage",
                    "base_currency": "INR",
                },
            )
            assert a_resp.status_code == 201
            account_id = a_resp.json()["data"]["id"]

            dep_resp = await client.post(
                f"{_PREFIX}/portfolios/{portfolio_id}/transactions",
                headers=owner_hdr,
                json={
                    "account_id": account_id,
                    "txn_type": "DEPOSIT",
                    "trade_date": "2026-12-20",
                    "settlement_date": "2026-12-20",
                    "settlement_status": "CONFIRMED",
                    "effective_at": "2026-12-20T10:00:00Z",
                    "currency": "INR",
                    "gross_amount": "100000.000000",
                    "net_amount": "100000.000000",
                    "is_external_cash_flow": True,
                    "source_type": "manual",
                    "idempotency_key": "s4-dep-1",
                    "legs": [
                        {
                            "entry_account_type": "CASH",
                            "direction": "DEBIT",
                            "amount": "100000.000000",
                            "currency": "INR",
                            "fx_rate_to_base": "1",
                        },
                        {
                            "entry_account_type": "EXTERNAL_CAPITAL",
                            "direction": "CREDIT",
                            "amount": "100000.000000",
                            "currency": "INR",
                            "fx_rate_to_base": "1",
                        },
                    ],
                },
            )
            assert dep_resp.status_code == 201

            buy_infy = await client.post(
                f"{_PREFIX}/portfolios/{portfolio_id}/transactions",
                headers=owner_hdr,
                json={
                    "account_id": account_id,
                    "txn_type": "BUY",
                    "trade_date": "2026-12-21",
                    "settlement_date": "2026-12-21",
                    "settlement_status": "CONFIRMED",
                    "effective_at": "2026-12-21T10:00:00Z",
                    "currency": "INR",
                    "gross_amount": "15000.000000",
                    "net_amount": "15000.000000",
                    "source_type": "manual",
                    "idempotency_key": "s4-buy-infy",
                    "legs": [
                        {
                            "entry_account_type": "ASSET_POSITION",
                            "direction": "DEBIT",
                            "amount": "15000.000000",
                            "currency": "INR",
                            "fx_rate_to_base": "1",
                            "instrument_id": str(infy_id),
                            "quantity": "10",
                            "unit_price": "1500",
                        },
                        {
                            "entry_account_type": "CASH",
                            "direction": "CREDIT",
                            "amount": "15000.000000",
                            "currency": "INR",
                            "fx_rate_to_base": "1",
                        },
                    ],
                },
            )
            assert buy_infy.status_code == 201

            dep_usd = await client.post(
                f"{_PREFIX}/portfolios/{portfolio_id}/transactions",
                headers=owner_hdr,
                json={
                    "account_id": account_id,
                    "txn_type": "DEPOSIT",
                    "trade_date": "2026-12-20",
                    "settlement_date": "2026-12-20",
                    "settlement_status": "CONFIRMED",
                    "effective_at": "2026-12-20T10:01:00Z",
                    "currency": "USD",
                    "fx_rate_to_base": "80",
                    "gross_amount": "300.000000",
                    "net_amount": "300.000000",
                    "is_external_cash_flow": True,
                    "source_type": "manual",
                    "idempotency_key": "s4-dep-usd",
                    "legs": [
                        {
                            "entry_account_type": "CASH",
                            "direction": "DEBIT",
                            "amount": "300.000000",
                            "currency": "USD",
                            "fx_rate_to_base": "80",
                        },
                        {
                            "entry_account_type": "EXTERNAL_CAPITAL",
                            "direction": "CREDIT",
                            "amount": "300.000000",
                            "currency": "USD",
                            "fx_rate_to_base": "80",
                        },
                    ],
                },
            )
            assert dep_usd.status_code == 201

            buy_aapl = await client.post(
                f"{_PREFIX}/portfolios/{portfolio_id}/transactions",
                headers=owner_hdr,
                json={
                    "account_id": account_id,
                    "txn_type": "BUY",
                    "trade_date": "2026-12-21",
                    "settlement_date": "2026-12-21",
                    "settlement_status": "CONFIRMED",
                    "effective_at": "2026-12-21T10:05:00Z",
                    "currency": "USD",
                    "fx_rate_to_base": "80",
                    "gross_amount": "300.000000",
                    "net_amount": "300.000000",
                    "source_type": "manual",
                    "idempotency_key": "s4-buy-aapl",
                    "legs": [
                        {
                            "entry_account_type": "ASSET_POSITION",
                            "direction": "DEBIT",
                            "amount": "300.000000",
                            "currency": "USD",
                            "fx_rate_to_base": "80",
                            "instrument_id": str(aapl_id),
                            "quantity": "2",
                            "unit_price": "150",
                        },
                        {
                            "entry_account_type": "CASH",
                            "direction": "CREDIT",
                            "amount": "300.000000",
                            "currency": "USD",
                            "fx_rate_to_base": "80",
                        },
                    ],
                },
            )
            assert buy_aapl.status_code == 201

            # 2. Security checks: unauthenticated -> 401; viewer writes -> 403; viewer portfolio reads -> 404.
            assert (
                await client.post(
                    f"{_PREFIX}/market-data/prices",
                    json={
                        "instrument_id": str(infy_id),
                        "provider_code": "nse_bhavcopy",
                        "price_date": "2026-12-24",
                        "price_timestamp": "2026-12-24T10:00:00Z",
                        "price_type": "EOD_CLOSE",
                        "close_price": "1850.5",
                        "currency": "INR",
                    },
                )
            ).status_code == 401
            assert (
                await client.post(
                    f"{_PREFIX}/market-data/prices",
                    headers=viewer_hdr,
                    json={
                        "instrument_id": str(infy_id),
                        "provider_code": "nse_bhavcopy",
                        "price_date": "2026-12-24",
                        "price_timestamp": "2026-12-24T10:00:00Z",
                        "price_type": "EOD_CLOSE",
                        "close_price": "1850.5",
                        "currency": "INR",
                    },
                )
            ).status_code == 403
            assert (
                await client.post(
                    f"{_PREFIX}/market-data/fx-rates",
                    headers=viewer_hdr,
                    json={
                        "base_currency": "USD",
                        "quote_currency": "INR",
                        "rate": "84",
                        "rate_date": "2026-12-24",
                        "rate_timestamp": "2026-12-24T10:00:00Z",
                        "rate_type": "REFERENCE_EOD",
                        "provider_code": "rbi_dbie",
                    },
                )
            ).status_code == 403
            assert (
                await client.post(
                    f"{_PREFIX}/portfolios/{portfolio_id}/valuations/compute",
                    headers=viewer_hdr,
                    json={"valuation_date": "2026-12-24"},
                )
            ).status_code == 403
            assert (
                await client.post(
                    f"{_PREFIX}/portfolios/{portfolio_id}/valuations/preview",
                    headers=viewer_hdr,
                    json={"valuation_date": "2026-12-24"},
                )
            ).status_code == 404
            assert (
                await client.get(
                    f"{_PREFIX}/portfolios/{portfolio_id}/valuations/holdings",
                    headers=viewer_hdr,
                )
            ).status_code == 404

            # 3. Ingest prices & FX rates via API (and verify idempotency).
            p1 = await client.post(
                f"{_PREFIX}/market-data/prices",
                headers=owner_hdr,
                json={
                    "instrument_id": str(infy_id),
                    "provider_code": "nse_bhavcopy",
                    "price_date": "2026-12-24",
                    "price_timestamp": "2026-12-24T10:00:00Z",
                    "price_type": "EOD_CLOSE",
                    "close_price": "1850.5",
                    "currency": "INR",
                },
            )
            assert p1.status_code == 200
            assert p1.json()["data"]["created"] is True
            assert p1.json()["data"]["price"]["close_price"] == "1850.5000000000"
            assert p1.json()["data"]["price"]["provider_code"] == "nse_bhavcopy"

            p1_dup = await client.post(
                f"{_PREFIX}/market-data/prices",
                headers=owner_hdr,
                json={
                    "instrument_id": str(infy_id),
                    "provider_code": "nse_bhavcopy",
                    "price_date": "2026-12-24",
                    "price_timestamp": "2026-12-24T10:00:00Z",
                    "price_type": "EOD_CLOSE",
                    "close_price": "1850.5",
                    "currency": "INR",
                },
            )
            assert p1_dup.status_code == 200
            assert p1_dup.json()["data"]["created"] is False

            p2 = await client.post(
                f"{_PREFIX}/market-data/prices",
                headers=owner_hdr,
                json={
                    "instrument_id": str(aapl_id),
                    "provider_code": "yfinance",
                    "price_date": "2026-12-24",
                    "price_timestamp": "2026-12-24T21:00:00Z",
                    "price_type": "EOD_CLOSE",
                    "close_price": "200",
                    "currency": "USD",
                },
            )
            assert p2.status_code == 200
            assert p2.json()["data"]["created"] is True

            fx1 = await client.post(
                f"{_PREFIX}/market-data/fx-rates",
                headers=owner_hdr,
                json={
                    "base_currency": "USD",
                    "quote_currency": "INR",
                    "rate": "84.0",
                    "rate_date": "2026-12-24",
                    "rate_timestamp": "2026-12-24T10:00:00Z",
                    "rate_type": "REFERENCE_EOD",
                    "provider_code": "rbi_dbie",
                },
            )
            assert fx1.status_code == 200
            assert fx1.json()["data"]["created"] is True
            assert fx1.json()["data"]["fx_rate"]["rate"] == "84.0000000000"

            # Verify market-data read endpoints.
            latest_p = await client.get(
                f"{_PREFIX}/market-data/prices/latest",
                headers=owner_hdr,
                params={"instrument_id": str(infy_id)},
            )
            assert latest_p.status_code == 200
            assert latest_p.json()["data"]["close_price"] == "1850.5000000000"
            assert latest_p.json()["data"]["provider_code"] == "nse_bhavcopy"

            hist_p = await client.get(
                f"{_PREFIX}/market-data/prices",
                headers=owner_hdr,
                params={"instrument_id": str(aapl_id)},
            )
            assert hist_p.status_code == 200
            assert len(hist_p.json()["data"]) == 1

            latest_fx = await client.get(
                f"{_PREFIX}/market-data/fx-rates/latest",
                headers=owner_hdr,
                params={"base_currency": "USD", "quote_currency": "INR"},
            )
            assert latest_fx.status_code == 200
            assert latest_fx.json()["data"]["rate"] == "84.0000000000"
            assert latest_fx.json()["data"]["provider_code"] == "rbi_dbie"

            hist_fx = await client.get(
                f"{_PREFIX}/market-data/fx-rates",
                headers=owner_hdr,
                params={"base_currency": "USD", "quote_currency": "INR"},
            )
            assert hist_fx.status_code == 200
            assert len(hist_fx.json()["data"]) == 1

            # 4. Preview valuation (must NOT persist) -> INFY = 18505, AAPL = 2*200*84 = 33600, Cash = 61000 => Total = 113105.
            prev = await client.post(
                f"{_PREFIX}/portfolios/{portfolio_id}/valuations/preview",
                headers=owner_hdr,
                json={
                    "valuation_date": "2026-12-24",
                    "as_of_ts": "2026-12-24T22:00:00Z",
                    "valuation_mode": "daily_snapshot",
                },
            )
            assert prev.status_code == 200
            pdata = prev.json()["data"]
            assert pdata["persisted"] is False
            assert pdata["completeness_status"] == "COMPLETE"
            assert pdata["total_market_value"] == "137105.000000"
            assert pdata["valued_market_value"] == "52105.000000"
            assert pdata["cash_value"] == "85000.000000"
            assert pdata["unrealized_pnl"] == "13105.000000"
            assert isinstance(pdata["total_market_value"], str)
            assert len(pdata["holdings"]) == 2
            by_sym = {h["symbol"]: h for h in pdata["holdings"]}
            assert by_sym["AAPL"]["price_source"] == "yfinance"
            assert by_sym["AAPL"]["fx_rate_used"] == "84.0000000000"
            assert by_sym["AAPL"]["market_value_base"] == "33600.000000"
            assert by_sym["INFY"]["price_source"] == "nse_bhavcopy"
            assert by_sym["INFY"]["market_value_base"] == "18505.000000"

            # Confirm preview did not persist.
            latest_before = await client.get(
                f"{_PREFIX}/portfolios/{portfolio_id}/valuations/latest",
                headers=owner_hdr,
            )
            assert latest_before.status_code == 200
            assert latest_before.json()["data"] is None

            # 5. Compute valuation rejects 'live' mode (persisted snapshots must be daily_snapshot),
            # then persists daily_snapshot cleanly.
            bad_comp = await client.post(
                f"{_PREFIX}/portfolios/{portfolio_id}/valuations/compute",
                headers=owner_hdr,
                json={
                    "valuation_date": "2026-12-24",
                    "as_of_ts": "2026-12-24T22:00:00Z",
                    "valuation_mode": "live",
                },
            )
            assert bad_comp.status_code == 422

            comp = await client.post(
                f"{_PREFIX}/portfolios/{portfolio_id}/valuations/compute",
                headers=owner_hdr,
                json={
                    "valuation_date": "2026-12-24",
                    "as_of_ts": "2026-12-24T22:00:00Z",
                    "valuation_mode": "daily_snapshot",
                },
            )
            assert comp.status_code == 200
            cdata = comp.json()["data"]
            assert cdata["persisted"] is True
            assert cdata["total_market_value"] == "137105.000000"

            latest_after = await client.get(
                f"{_PREFIX}/portfolios/{portfolio_id}/valuations/latest",
                headers=owner_hdr,
            )
            assert latest_after.status_code == 200
            assert latest_after.json()["data"]["total_market_value"] == "137105.000000"
            assert latest_after.json()["data"]["stale_fx_count"] == 0

            holdings_get = await client.get(
                f"{_PREFIX}/portfolios/{portfolio_id}/valuations/holdings",
                headers=owner_hdr,
                params={"valuation_date": "2026-12-24", "valuation_mode": "daily_snapshot"},
            )
            assert holdings_get.status_code == 200
            assert holdings_get.json()["data"]["persisted"] is False
            assert len(holdings_get.json()["data"]["holdings"]) == 2
