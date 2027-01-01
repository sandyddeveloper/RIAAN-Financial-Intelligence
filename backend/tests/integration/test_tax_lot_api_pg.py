"""PostgreSQL 18 integration tests for Phase A1.4 FIFO Tax Lots & Capital Gains APIs."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from app.accounting.services.commands import JournalLegInput, PostTransactionCommand
from app.accounting.services.posting_service import PostingService
from app.accounting.types import SettlementStatus, SourceType, TxnType
from app.core.security import create_access_token, hash_password
from app.db.models.accounting import Account, AssetCategory, FinancialInstrument, Portfolio
from app.db.models.user import AuthSession, User
from app.main import create_app
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import TEST_JWT_SECRET, make_test_settings

pytestmark = pytest.mark.integration

_PREFIX = "/api/v1"


async def _seed_api_context(
    engine: AsyncEngine,
) -> tuple[
    dict[str, str],
    dict[str, str],
    dict[str, str],
    UUID,
    UUID,
    UUID,
    UUID,
]:
    """Create owner1, viewer, owner2, plus owner1's portfolio/account/instrument."""
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    o1_id, v_id, o2_id = uuid4(), uuid4(), uuid4()
    o1_sess, v_sess, o2_sess = uuid4(), uuid4(), uuid4()

    async with factory() as s:
        pw = hash_password("ApiTaxPass!9")
        s.add_all(
            [
                User(
                    id=o1_id,
                    email=f"o1-{o1_id.hex[:8]}@riaan.local",
                    password_hash=pw,
                    display_name="Owner 1",
                    role="owner",
                    is_active=True,
                ),
                User(
                    id=v_id,
                    email=f"v-{v_id.hex[:8]}@riaan.local",
                    password_hash=pw,
                    display_name="Viewer",
                    role="viewer",
                    is_active=True,
                ),
                User(
                    id=o2_id,
                    email=f"o2-{o2_id.hex[:8]}@riaan.local",
                    password_hash=pw,
                    display_name="Owner 2",
                    role="owner",
                    is_active=True,
                ),
            ]
        )
        await s.flush()
        exp = datetime(2030, 1, 1, tzinfo=timezone.utc)
        s.add_all(
            [
                AuthSession(
                    id=o1_sess, user_id=o1_id, refresh_token_hash=o1_id.hex * 2, expires_at=exp
                ),
                AuthSession(
                    id=v_sess, user_id=v_id, refresh_token_hash=v_id.hex * 2, expires_at=exp
                ),
                AuthSession(
                    id=o2_sess, user_id=o2_id, refresh_token_hash=o2_id.hex * 2, expires_at=exp
                ),
            ]
        )
        p = Portfolio(user_id=o1_id, name="A14 Tax Portfolio", base_currency="INR", is_default=True)
        s.add(p)
        await s.flush()
        a = Account(
            user_id=o1_id,
            portfolio_id=p.id,
            label="Demat A14",
            account_type="demat_equity",
            institution_name="Zerodha",
            base_currency="INR",
        )
        cat = AssetCategory(
            code=f"IN_EQ_A14_{o1_id.hex[:6]}",
            name="Indian Equity A14",
            asset_group="equity",
            default_allows_fractional=False,
            default_quantity_scale=0,
            default_valuation_basis="market_close",
            default_stale_hours=24,
        )
        s.add_all([a, cat])
        await s.flush()
        inst = FinancialInstrument(
            category_id=cat.id,
            canonical_symbol=f"INFY_{o1_id.hex[:6]}",
            name="Infosys A14",
            exchange_code="NSE",
            currency="INR",
            country_code="IN",
            allows_fractional=False,
            quantity_scale=0,
            valuation_basis="market_close",
        )
        s.add(inst)
        await s.commit()

    def _hdr(uid: UUID, role: str, sid: UUID) -> dict[str, str]:
        tok, _ = create_access_token(
            user_id=uid,
            session_id=sid,
            role=role,
            secret_key=TEST_JWT_SECRET,
        )
        return {"Authorization": f"Bearer {tok}"}

    return (
        _hdr(o1_id, "owner", o1_sess),
        _hdr(v_id, "viewer", v_sess),
        _hdr(o2_id, "owner", o2_sess),
        o1_id,
        p.id,
        a.id,
        inst.id,
    )


async def test_a14_tax_lots_rebuild_read_models_and_security_pg(
    db_engine: AsyncEngine,
) -> None:
    o1_hdr, v_hdr, o2_hdr, o1_id, pid, aid, inst_id = await _seed_api_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    app = create_app(settings=make_test_settings())
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            base = f"{_PREFIX}/portfolios/{pid}/tax-lots"

            # 1. Empty portfolio reads return clean empty/zeroed read models with disclaimer
            r_empty_lots = await client.get(base, headers=o1_hdr)
            assert r_empty_lots.status_code == 200
            assert r_empty_lots.json()["data"] == []

            r_empty_sum = await client.get(f"{base}/summary", headers=o1_hdr)
            assert r_empty_sum.status_code == 200
            sum_empty = r_empty_sum.json()["data"]
            assert sum_empty["rebuild_run_id"] is None
            assert sum_empty["total_realized_gain_base"] == "0.000000"
            assert "disclaimer" in sum_empty and sum_empty["disclaimer"]

            # 2. Seed ledger transactions: DEPOSIT, pre-2018 BUY (10 @ 100), 2024 BUY (10 @ 250), 2025 SELL (15 @ 300)
            async with factory() as s:
                poster = PostingService(s)
                await poster.post_transaction(
                    PostTransactionCommand(
                        user_id=o1_id,
                        portfolio_id=pid,
                        account_id=aid,
                        txn_type=TxnType.DEPOSIT,
                        trade_date=date(2016, 1, 1),
                        settlement_date=date(2016, 1, 1),
                        settlement_status=SettlementStatus.CONFIRMED,
                        effective_at=datetime(2016, 1, 1, 9, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("50000"),
                        net_amount=Decimal("50000"),
                        is_external_cash_flow=True,
                        source_type=SourceType.MANUAL,
                        idempotency_key="a14-dep",
                        legs=(
                            JournalLegInput("CASH", "DEBIT", Decimal("50000"), "INR"),
                            JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("50000"), "INR"),
                        ),
                    )
                )
                b1 = await poster.post_transaction(
                    PostTransactionCommand(
                        user_id=o1_id,
                        portfolio_id=pid,
                        account_id=aid,
                        txn_type=TxnType.BUY,
                        trade_date=date(2017, 5, 10),
                        settlement_date=date(2017, 5, 10),
                        settlement_status=SettlementStatus.CONFIRMED,
                        effective_at=datetime(2017, 5, 10, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("1000"),
                        net_amount=Decimal("1000"),
                        source_type=SourceType.MANUAL,
                        idempotency_key="a14-b1",
                        legs=(
                            JournalLegInput(
                                "ASSET_POSITION",
                                "DEBIT",
                                Decimal("1000"),
                                "INR",
                                instrument_id=inst_id,
                                quantity=Decimal("10"),
                                unit_price=Decimal("100"),
                            ),
                            JournalLegInput("CASH", "CREDIT", Decimal("1000"), "INR"),
                        ),
                    )
                )
                await poster.post_transaction(
                    PostTransactionCommand(
                        user_id=o1_id,
                        portfolio_id=pid,
                        account_id=aid,
                        txn_type=TxnType.BUY,
                        trade_date=date(2024, 10, 1),
                        settlement_date=date(2024, 10, 1),
                        settlement_status=SettlementStatus.CONFIRMED,
                        effective_at=datetime(2024, 10, 1, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("2500"),
                        net_amount=Decimal("2500"),
                        source_type=SourceType.MANUAL,
                        idempotency_key="a14-b2",
                        legs=(
                            JournalLegInput(
                                "ASSET_POSITION",
                                "DEBIT",
                                Decimal("2500"),
                                "INR",
                                instrument_id=inst_id,
                                quantity=Decimal("10"),
                                unit_price=Decimal("250"),
                            ),
                            JournalLegInput("CASH", "CREDIT", Decimal("2500"), "INR"),
                        ),
                    )
                )
                await poster.post_transaction(
                    PostTransactionCommand(
                        user_id=o1_id,
                        portfolio_id=pid,
                        account_id=aid,
                        txn_type=TxnType.SELL,
                        trade_date=date(2025, 3, 1),
                        settlement_date=date(2025, 3, 1),
                        settlement_status=SettlementStatus.CONFIRMED,
                        effective_at=datetime(2025, 3, 1, 11, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("4500"),
                        net_amount=Decimal("4500"),
                        source_type=SourceType.MANUAL,
                        idempotency_key="a14-s1",
                        legs=(
                            JournalLegInput("CASH", "DEBIT", Decimal("4500"), "INR"),
                            JournalLegInput(
                                "ASSET_POSITION",
                                "CREDIT",
                                Decimal("4500"),
                                "INR",
                                instrument_id=inst_id,
                                quantity=Decimal("15"),
                                unit_price=Decimal("300"),
                            ),
                        ),
                    )
                )
                await s.commit()

            # 3. Security matrix: unauthenticated (401), viewer write (403), foreign owner (404)
            for path in [base, f"{base}/disposals", f"{base}/summary", f"{base}/rebuild-runs"]:
                assert (await client.get(path)).status_code == 401
                assert (await client.get(path, headers=o2_hdr)).status_code == 404

            assert (await client.post(f"{base}/rebuild", json={})).status_code == 401
            assert (await client.post(f"{base}/rebuild", json={}, headers=v_hdr)).status_code == 403
            assert (await client.post(f"{base}/rebuild", json={}, headers=o2_hdr)).status_code == 404

            # 4. Owner triggers rebuild with Sec 112A evidence (FMV = 180 -> LTCG basis = 1800, gain = 1200; STCG basis = 1250, gain = 250)
            r_reb = await client.post(
                f"{base}/rebuild",
                headers=o1_hdr,
                json={
                    "tax_rule_version": "in_2025_v1",
                    "trigger_reason": "api_rebuild",
                    "sec_112a_evidence": {
                        str(b1.transaction_id): {
                            "eligible": True,
                            "fmv_2018_01_31_base": "180",
                            "provenance_note": "STT paid on buy & sell",
                        }
                    },
                },
            )
            assert r_reb.status_code == 200
            reb_data = r_reb.json()["data"]
            run_id = reb_data["rebuild_run_id"]
            assert reb_data["lot_count"] == 2
            assert reb_data["disposal_count"] == 2
            assert reb_data["open_lot_count"] == 1
            assert len(reb_data["sec_112a_provenance"]) == 1

            # 5. Read open vs closed lots + filters + pagination
            r_open = await client.get(f"{base}?include_closed=false", headers=o1_hdr)
            assert r_open.status_code == 200
            assert len(r_open.json()["data"]) == 1
            assert Decimal(r_open.json()["data"][0]["remaining_qty"]) == Decimal("5")

            r_all_lots = await client.get(
                f"{base}?include_closed=true&instrument_id={inst_id}&limit=1&offset=0",
                headers=o1_hdr,
            )
            assert r_all_lots.status_code == 200
            assert len(r_all_lots.json()["data"]) == 1
            assert r_all_lots.json()["pagination"]["total"] == 2

            # 6. Read disposals filtered by term_classification
            r_ltcg = await client.get(
                f"{base}/disposals?term_classification=LTCG", headers=o1_hdr
            )
            assert r_ltcg.status_code == 200
            ltcg_rows = r_ltcg.json()["data"]
            assert len(ltcg_rows) == 1
            assert ltcg_rows[0]["grandfathering_applied"] is True
            assert Decimal(ltcg_rows[0]["realized_gain_base"]) == Decimal("1200")

            r_stcg = await client.get(
                f"{base}/disposals?term_classification=STCG", headers=o1_hdr
            )
            assert r_stcg.status_code == 200
            assert Decimal(r_stcg.json()["data"][0]["realized_gain_base"]) == Decimal("250")

            # 7. Read summary & rebuild-runs
            r_sum = await client.get(f"{base}/summary?rebuild_run_id={run_id}", headers=o1_hdr)
            assert r_sum.status_code == 200
            s_data = r_sum.json()["data"]
            assert Decimal(s_data["ltcg_realized_gain_base"]) == Decimal("1200")
            assert Decimal(s_data["stcg_realized_gain_base"]) == Decimal("250")
            assert Decimal(s_data["total_realized_gain_base"]) == Decimal("1450")
            assert s_data["open_lot_count"] == 1
            assert Decimal(s_data["open_cost_basis_base"]) == Decimal("1250")
            assert s_data["sec_112a_grandfathered_count"] == 1

            r_runs = await client.get(f"{base}/rebuild-runs", headers=o1_hdr)
            assert r_runs.status_code == 200
            assert len(r_runs.json()["data"]) == 1
            assert r_runs.json()["data"][0]["id"] == run_id

            # 8. Unknown / foreign rebuild_run_id returns 404
            assert (
                await client.get(f"{base}/summary?rebuild_run_id={uuid4()}", headers=o1_hdr)
            ).status_code == 404

            # 9. Invalid date range (from_date > to_date) returns 422 on both /disposals and /summary
            assert (
                await client.get(
                    f"{base}/disposals?from_date=2025-12-31&to_date=2025-01-01",
                    headers=o1_hdr,
                )
            ).status_code == 422
            assert (
                await client.get(
                    f"{base}/summary?from_date=2025-12-31&to_date=2025-01-01",
                    headers=o1_hdr,
                )
            ).status_code == 422
