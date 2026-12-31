"""PostgreSQL 18 integration tests for Task 3.2 Phase 3 accounting APIs, ownership, and security."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from app.core.audit import verify_audit_chain
from app.core.security import create_access_token, hash_password
from app.db.models.accounting import (
    AssetCategory,
    FinancialInstrument,
    Portfolio,
    ReconciliationRecord,
)
from app.db.models.user import AuthSession, User
from app.main import create_app
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import TEST_JWT_SECRET, make_test_settings

pytestmark = pytest.mark.integration

_PREFIX = "/api/v1"


async def _seed_owner_and_viewer(
    engine: AsyncEngine,
) -> tuple[dict[str, str], dict[str, str], UUID]:
    """Reset DB and return auth headers for owner (user1), viewer (user2), and an active INFY instrument."""
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    owner_id, viewer_id = uuid4(), uuid4()
    owner_sess, viewer_sess = uuid4(), uuid4()
    inst_id = uuid4()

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
                    User(id=owner_id, email="owner@riaan.local", display_name="Owner", password_hash=pw, role="owner", is_active=True),
                    User(id=viewer_id, email="viewer@riaan.local", display_name="Viewer", password_hash=pw, role="viewer", is_active=True),
                ]
            )
            await session.flush()
            exp = datetime(2030, 1, 1, tzinfo=timezone.utc)
            session.add_all(
                [
                    AuthSession(id=owner_sess, user_id=owner_id, refresh_token_hash="a" * 64, expires_at=exp),
                    AuthSession(id=viewer_sess, user_id=viewer_id, refresh_token_hash="b" * 64, expires_at=exp),
                ]
            )
            eq_cat = (await session.execute(select(AssetCategory).where(AssetCategory.code == "IN_EQUITY"))).scalar_one()
            session.add(
                FinancialInstrument(
                    id=inst_id,
                    category_id=eq_cat.id,
                    canonical_symbol="INFY",
                    name="Infosys Ltd",
                    exchange_code="NSE",
                    currency="INR",
                    allows_fractional=False,
                    quantity_scale=0,
                    valuation_basis="market_close",
                    allows_short=False,
                    is_active=True,
                )
            )

    owner_tok, _ = create_access_token(user_id=owner_id, session_id=owner_sess, role="owner", secret_key=TEST_JWT_SECRET)
    viewer_tok, _ = create_access_token(user_id=viewer_id, session_id=viewer_sess, role="viewer", secret_key=TEST_JWT_SECRET)
    return (
        {"Authorization": f"Bearer {owner_tok}"},
        {"Authorization": f"Bearer {viewer_tok}"},
        inst_id,
    )


async def test_accounting_api_end_to_end_lifecycle_and_security(db_engine: AsyncEngine) -> None:
    owner_hdr, viewer_hdr, inst_id = await _seed_owner_and_viewer(db_engine)
    app = create_app(make_test_settings())
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # 1. Unauthenticated access rejected (401).
            r_unauth = await client.get(f"{_PREFIX}/portfolios")
            assert r_unauth.status_code == 401

            # 2. Viewer cannot create portfolio (403).
            r_viewer = await client.post(
                f"{_PREFIX}/portfolios",
                headers=viewer_hdr,
                json={"name": "ViewerPort", "base_currency": "INR"},
            )
            assert r_viewer.status_code == 403

            # 3. Owner creates two portfolios; default policy enforces only 1 default.
            p1_res = await client.post(
                f"{_PREFIX}/portfolios",
                headers=owner_hdr,
                json={"name": "Core", "base_currency": "INR", "is_default": True},
            )
            assert p1_res.status_code == 201
            p1_id = p1_res.json()["data"]["id"]

            p2_res = await client.post(
                f"{_PREFIX}/portfolios",
                headers=owner_hdr,
                json={"name": "Global", "base_currency": "INR", "is_default": True},
            )
            assert p2_res.status_code == 201
            p2_id = p2_res.json()["data"]["id"]

            list_p = (await client.get(f"{_PREFIX}/portfolios", headers=owner_hdr)).json()["data"]
            defaults = {p["id"]: p["is_default"] for p in list_p}
            assert defaults == {p1_id: False, p2_id: True}

            # 4. Cross-user access returns 404 (no existence leak).
            assert (await client.get(f"{_PREFIX}/portfolios/{p1_id}", headers=viewer_hdr)).status_code == 404

            # 5. Create account (masks external_ref, never exposes encrypted ref).
            a1_res = await client.post(
                f"{_PREFIX}/portfolios/{p1_id}/accounts",
                headers=owner_hdr,
                json={
                    "account_type": "demat_equity",
                    "institution_name": "Groww",
                    "label": "Main Demat",
                    "base_currency": "INR",
                    "external_ref": "1208160012345678",
                },
            )
            assert a1_res.status_code == 201
            a1_data = a1_res.json()["data"]
            a1_id = a1_data["id"]
            assert a1_data["external_ref_masked"] == "****5678"
            assert "external_ref_encrypted" not in a1_data

            # Cross-portfolio account lookup returns 404.
            assert (
                await client.get(f"{_PREFIX}/portfolios/{p2_id}/accounts/{a1_id}", headers=owner_hdr)
            ).status_code == 404

            # 6. Instrument lookup.
            inst_list = (await client.get(f"{_PREFIX}/instruments?search=INFY", headers=owner_hdr)).json()
            assert inst_list["pagination"]["total"] == 1
            assert inst_list["data"][0]["id"] == str(inst_id)

            # 7. Transaction preview (read-only) + posting + idempotent replay.
            deposit_payload = {
                "account_id": a1_id,
                "txn_type": "DEPOSIT",
                "trade_date": "2026-12-27",
                "settlement_date": "2026-12-27",
                "settlement_status": "CONFIRMED",
                "effective_at": "2026-12-27T10:00:00Z",
                "currency": "INR",
                "gross_amount": "10000",
                "net_amount": "10000",
                "is_external_cash_flow": True,
                "source_type": "manual",
                "idempotency_key": "api-dep-1",
                "legs": [
                    {"entry_account_type": "CASH", "direction": "DEBIT", "amount": "10000", "currency": "INR"},
                    {"entry_account_type": "EXTERNAL_CAPITAL", "direction": "CREDIT", "amount": "10000", "currency": "INR"},
                ],
            }
            prev = await client.post(
                f"{_PREFIX}/portfolios/{p1_id}/transactions/preview",
                headers=owner_hdr,
                json=deposit_payload,
            )
            assert prev.status_code == 200
            assert prev.json()["data"]["valid"] is True
            assert prev.json()["data"]["already_posted"] is False

            post1 = await client.post(
                f"{_PREFIX}/portfolios/{p1_id}/transactions",
                headers=owner_hdr,
                json=deposit_payload,
            )
            assert post1.status_code == 201
            dep_id = post1.json()["data"]["id"]
            assert post1.json()["data"]["idempotent_replay"] is False

            post2 = await client.post(
                f"{_PREFIX}/portfolios/{p1_id}/transactions",
                headers=owner_hdr,
                json=deposit_payload,
            )
            assert post2.status_code == 201
            assert post2.json()["data"]["id"] == dep_id
            assert post2.json()["data"]["idempotent_replay"] is True

            # 8. Invalid journal rejected cleanly (422) and leaves no partial state.
            bad_buy = await client.post(
                f"{_PREFIX}/portfolios/{p1_id}/transactions",
                headers=owner_hdr,
                json={
                    "account_id": a1_id,
                    "txn_type": "BUY",
                    "trade_date": "2026-12-27",
                    "settlement_date": "2026-12-28",
                    "settlement_status": "CONFIRMED",
                    "effective_at": "2026-12-27T10:05:00Z",
                    "currency": "INR",
                    "gross_amount": "5000",
                    "net_amount": "5000",
                    "source_type": "manual",
                    "idempotency_key": "bad-buy",
                    "legs": [
                        {"entry_account_type": "ASSET_POSITION", "direction": "DEBIT", "amount": "5000", "currency": "INR", "instrument_id": str(inst_id), "quantity": "10"},
                        {"entry_account_type": "CASH", "direction": "CREDIT", "amount": "4900", "currency": "INR"},
                    ],
                },
            )
            assert bad_buy.status_code == 422

            # 9. Valid BUY (T+1 unsettled cash) -> verify cash & position reads -> reverse -> verify restored.
            buy_res = await client.post(
                f"{_PREFIX}/portfolios/{p1_id}/transactions",
                headers=owner_hdr,
                json={
                    "account_id": a1_id,
                    "txn_type": "BUY",
                    "trade_date": "2026-12-27",
                    "settlement_date": "2026-12-28",
                    "settlement_status": "CONFIRMED",
                    "effective_at": "2026-12-27T10:10:00Z",
                    "currency": "INR",
                    "gross_amount": "5000",
                    "net_amount": "5000",
                    "source_type": "manual",
                    "idempotency_key": "api-buy-1",
                    "legs": [
                        {"entry_account_type": "ASSET_POSITION", "direction": "DEBIT", "amount": "5000", "currency": "INR", "instrument_id": str(inst_id), "quantity": "10"},
                        {"entry_account_type": "CASH", "direction": "CREDIT", "amount": "5000", "currency": "INR"},
                    ],
                },
            )
            assert buy_res.status_code == 201
            buy_id = buy_res.json()["data"]["id"]

            cash_data = (await client.get(f"{_PREFIX}/portfolios/{p1_id}/cash-balances", headers=owner_hdr)).json()["data"]
            assert cash_data[0]["settled_balance"] == "10000.000000"
            assert cash_data[0]["unsettled_balance"] == "-5000.000000"
            assert cash_data[0]["available_balance"] == "5000.000000"

            pos_data = (await client.get(f"{_PREFIX}/portfolios/{p1_id}/positions", headers=owner_hdr)).json()["data"]
            assert len(pos_data) == 1
            assert pos_data[0]["quantity"] == "10.000000000000"
            assert pos_data[0]["cost_basis_base"] == "5000.000000"

            # Pagination & filtering on transactions.
            txns_buy = (
                await client.get(f"{_PREFIX}/portfolios/{p1_id}/transactions?txn_type=BUY&limit=1&offset=0", headers=owner_hdr)
            ).json()
            assert txns_buy["pagination"]["total"] == 1
            assert txns_buy["data"][0]["id"] == buy_id

            # Reverse BUY -> position returns to 0, unsettled cash clears.
            rev_res = await client.post(
                f"{_PREFIX}/portfolios/{p1_id}/transactions/{buy_id}/reverse",
                headers=owner_hdr,
                json={"notes": "Undo API buy"},
            )
            assert rev_res.status_code == 201
            assert rev_res.json()["data"]["is_reversal"] is True

            pos_after = (await client.get(f"{_PREFIX}/portfolios/{p1_id}/positions", headers=owner_hdr)).json()["data"]
            assert pos_after == []
            cash_after = (await client.get(f"{_PREFIX}/portfolios/{p1_id}/cash-balances", headers=owner_hdr)).json()["data"]
            assert cash_after[0]["available_balance"] == "10000.000000"

            # Read endpoints for valuations, reconciliation, and imports return valid empty envelopes.
            assert (await client.get(f"{_PREFIX}/portfolios/{p1_id}/valuations/latest", headers=owner_hdr)).json()["data"] is None
            assert (await client.get(f"{_PREFIX}/portfolios/{p1_id}/reconciliation", headers=owner_hdr)).json()["data"] == []
            assert (await client.get(f"{_PREFIX}/portfolios/{p1_id}/imports", headers=owner_hdr)).json()["data"] == []

    # Verify audit chain integrity end-to-end.
    async with factory() as session:
        audit_res = await verify_audit_chain(session)
        assert audit_res.valid is True
        assert audit_res.total_events == 6
        cnt = (await session.execute(select(func.count()).select_from(User))).scalar_one()
        assert cnt == 2


async def test_failed_commit_cannot_return_201_on_accounting_write(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Function-scoped DB dependency must commit before sending HTTP 201."""
    owner_hdr, _viewer_hdr, _inst_id = await _seed_owner_and_viewer(db_engine)
    app = create_app(make_test_settings())
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async def failing_commit(self: AsyncSession) -> None:
        raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(AsyncSession, "commit", failing_commit)

    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        ) as client:
            res = await client.post(
                f"{_PREFIX}/portfolios",
                headers=owner_hdr,
                json={"name": "ShouldFail", "base_currency": "INR"},
            )
            assert res.status_code == 500

    async with factory() as session:
        cnt = (await session.execute(select(func.count()).select_from(Portfolio))).scalar_one()
        assert cnt == 0


async def test_deterministic_pagination_and_default_portfolio_deactivation(
    db_engine: AsyncEngine,
) -> None:
    """Verify deterministic tie-breaker pagination and default-portfolio deactivation invariant."""
    owner_hdr, _viewer_hdr, inst_id = await _seed_owner_and_viewer(db_engine)
    app = create_app(make_test_settings())

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            p_res = await client.post(
                f"{_PREFIX}/portfolios",
                headers=owner_hdr,
                json={"name": "Core", "base_currency": "INR", "is_default": True},
            )
            assert p_res.status_code == 201
            p_id = p_res.json()["data"]["id"]

            # Reject setting is_default=True while deactivating.
            bad_patch = await client.patch(
                f"{_PREFIX}/portfolios/{p_id}",
                headers=owner_hdr,
                json={"is_active": False, "is_default": True},
            )
            assert bad_patch.status_code == 422

            # Create two accounts in the same portfolio and post same-date buys for same instrument.
            a1 = (
                await client.post(
                    f"{_PREFIX}/portfolios/{p_id}/accounts",
                    headers=owner_hdr,
                    json={"account_type": "demat_equity", "institution_name": "Groww", "label": "Acct1", "base_currency": "INR"},
                )
            ).json()["data"]["id"]
            a2 = (
                await client.post(
                    f"{_PREFIX}/portfolios/{p_id}/accounts",
                    headers=owner_hdr,
                    json={"account_type": "demat_equity", "institution_name": "Zerodha", "label": "Acct2", "base_currency": "INR"},
                )
            ).json()["data"]["id"]

            for idx, aid in enumerate((a1, a2), start=1):
                r = await client.post(
                    f"{_PREFIX}/portfolios/{p_id}/transactions",
                    headers=owner_hdr,
                    json={
                        "account_id": aid,
                        "txn_type": "BUY",
                        "trade_date": "2026-12-27",
                        "settlement_date": "2026-12-27",
                        "settlement_status": "CONFIRMED",
                        "effective_at": "2026-12-27T10:00:00Z",
                        "currency": "INR",
                        "gross_amount": "100",
                        "net_amount": "100",
                        "source_type": "manual",
                        "idempotency_key": f"pag-buy-{idx}",
                        "legs": [
                            {"entry_account_type": "ASSET_POSITION", "direction": "DEBIT", "amount": "100", "currency": "INR", "instrument_id": str(inst_id), "quantity": "1"},
                            {"entry_account_type": "CASH", "direction": "CREDIT", "amount": "100", "currency": "INR"},
                        ],
                    },
                )
                assert r.status_code == 201

            page1 = (
                await client.get(f"{_PREFIX}/portfolios/{p_id}/positions/history?limit=1&offset=0", headers=owner_hdr)
            ).json()
            page2 = (
                await client.get(f"{_PREFIX}/portfolios/{p_id}/positions/history?limit=1&offset=1", headers=owner_hdr)
            ).json()
            assert page1["pagination"]["total"] == 2
            assert page2["pagination"]["total"] == 2
            assert page1["data"][0]["id"] != page2["data"][0]["id"]

            # Deactivating default portfolio clears is_default atomically.
            deact = await client.patch(
                f"{_PREFIX}/portfolios/{p_id}",
                headers=owner_hdr,
                json={"is_active": False},
            )
            assert deact.status_code == 200
            assert deact.json()["data"]["is_active"] is False
            assert deact.json()["data"]["is_default"] is False


async def test_reconciliation_endpoint_formats_precision_by_scope(
    db_engine: AsyncEngine,
) -> None:
    """HOLDING_QTY uses 12dp unit precision; COST_BASIS and CASH_BALANCE use 6dp fiat precision."""
    owner_hdr, _viewer_hdr, inst_id = await _seed_owner_and_viewer(db_engine)
    app = create_app(make_test_settings())
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            p_res = await client.post(
                f"{_PREFIX}/portfolios",
                headers=owner_hdr,
                json={"name": "ReconPort", "base_currency": "INR"},
            )
            assert p_res.status_code == 201
            p_id = UUID(p_res.json()["data"]["id"])

            async with factory() as session:
                async with session.begin():
                    owner_id = (await session.execute(select(Portfolio.user_id).where(Portfolio.id == p_id))).scalar_one()
                    d = date(2026, 12, 29)
                    session.add_all(
                        [
                            ReconciliationRecord(
                                user_id=owner_id,
                                portfolio_id=p_id,
                                instrument_id=inst_id,
                                run_id=uuid4(),
                                statement_date=d,
                                as_of_date=d,
                                reconciliation_scope="HOLDING_QTY",
                                source_side="cas_cams",
                                run_key_sha256="a" * 64,
                                ledger_value=Decimal("10"),
                                external_value=Decimal("10.001"),
                                difference=Decimal("-0.001"),
                                tolerance_used=Decimal("0.001"),
                                unit_or_currency="UNITS",
                                status="WITHIN_TOLERANCE",
                            ),
                            ReconciliationRecord(
                                user_id=owner_id,
                                portfolio_id=p_id,
                                instrument_id=inst_id,
                                run_id=uuid4(),
                                statement_date=d,
                                as_of_date=d,
                                reconciliation_scope="COST_BASIS",
                                source_side="broker_statement",
                                run_key_sha256="b" * 64,
                                ledger_value=Decimal("5000"),
                                external_value=Decimal("5000.50"),
                                difference=Decimal("-0.50"),
                                tolerance_used=Decimal("1.00"),
                                unit_or_currency="INR",
                                status="WITHIN_TOLERANCE",
                            ),
                            ReconciliationRecord(
                                user_id=owner_id,
                                portfolio_id=p_id,
                                run_id=uuid4(),
                                statement_date=d,
                                as_of_date=d,
                                reconciliation_scope="CASH_BALANCE",
                                source_side="broker_statement",
                                run_key_sha256="c" * 64,
                                ledger_value=Decimal("1000"),
                                external_value=Decimal("1000.01"),
                                difference=Decimal("-0.01"),
                                tolerance_used=Decimal("0.01"),
                                unit_or_currency="INR",
                                status="WITHIN_TOLERANCE",
                            ),
                        ]
                    )

            rows = (
                await client.get(f"{_PREFIX}/portfolios/{p_id}/reconciliation", headers=owner_hdr)
            ).json()["data"]
            by_scope = {r["reconciliation_scope"]: r for r in rows}

            assert by_scope["HOLDING_QTY"]["ledger_value"] == "10.000000000000"
            assert by_scope["HOLDING_QTY"]["tolerance_used"] == "0.001000000000"

            assert by_scope["COST_BASIS"]["ledger_value"] == "5000.000000"
            assert by_scope["COST_BASIS"]["tolerance_used"] == "1.000000"

            assert by_scope["CASH_BALANCE"]["ledger_value"] == "1000.000000"
            assert by_scope["CASH_BALANCE"]["difference"] == "-0.010000"
            assert by_scope["CASH_BALANCE"]["tolerance_used"] == "0.010000"
