"""PostgreSQL 18 integration audit tests for Phase A1.5 (FIFO Tax Lots & Indian Capital Gains)."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from app.accounting.schemas.corporate_actions import (
    ApplyCorporateActionRequest,
    ApproveCorporateActionRequest,
    CreateCorporateActionRequest,
    PreviewCorporateActionRequest,
)
from app.accounting.services.commands import JournalLegInput, PostTransactionCommand
from app.accounting.services.corporate_action_service import (
    CorporateActionApplicationService,
    CorporateActionEventService,
)
from app.accounting.services.posting_service import PostingService
from app.accounting.types import (
    CorporateActionEventStatus,
    CorporateActionType,
    SettlementStatus,
    SourceType,
    TxnType,
)
from app.core.security import create_access_token, hash_password
from app.db.models.accounting import (
    Account,
    AssetCategory,
    FinancialInstrument,
    Portfolio,
    PositionSnapshot,
    TaxLot,
    TaxLotDisposal,
    TaxLotRebuildRun,
)
from app.db.models.user import AuthSession, User
from app.main import create_app
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import TEST_JWT_SECRET, make_test_settings

pytestmark = pytest.mark.integration

_PREFIX = "/api/v1"


async def _seed_a15_audit_context(engine: AsyncEngine) -> dict[str, object]:
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    o1_id, v_id, o2_id = uuid4(), uuid4(), uuid4()
    o1_sess, v_sess, o2_sess = uuid4(), uuid4(), uuid4()

    async with factory() as s:
        pw = hash_password("A15AuditPass!9")
        s.add_all(
            [
                User(
                    id=o1_id,
                    email=f"a15-o1-{o1_id.hex[:8]}@riaan.local",
                    password_hash=pw,
                    display_name="A15 Owner 1",
                    role="owner",
                    is_active=True,
                ),
                User(
                    id=v_id,
                    email=f"a15-v-{v_id.hex[:8]}@riaan.local",
                    password_hash=pw,
                    display_name="A15 Viewer",
                    role="viewer",
                    is_active=True,
                ),
                User(
                    id=o2_id,
                    email=f"a15-o2-{o2_id.hex[:8]}@riaan.local",
                    password_hash=pw,
                    display_name="A15 Owner 2",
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
        p1 = Portfolio(
            user_id=o1_id, name="A15 Audit Portfolio", base_currency="INR", is_default=True
        )
        pv = Portfolio(
            user_id=v_id, name="A15 Viewer Portfolio", base_currency="INR", is_default=True
        )
        s.add_all([p1, pv])
        await s.flush()

        a_f1 = Account(
            user_id=o1_id,
            portfolio_id=p1.id,
            label="MF Folio A",
            account_type="demat_equity",
            institution_name="CAMS",
            base_currency="INR",
            metadata_json={"folio": "FOL-A"},
        )
        a_f2 = Account(
            user_id=o1_id,
            portfolio_id=p1.id,
            label="MF Folio B",
            account_type="demat_equity",
            institution_name="CAMS",
            base_currency="INR",
            metadata_json={"folio": "FOL-B"},
        )
        cat_eq = AssetCategory(
            code=f"IN_EQ_A15_{o1_id.hex[:6]}",
            name="Indian Equity A15",
            asset_group="equity",
            default_allows_fractional=False,
            default_quantity_scale=0,
            default_valuation_basis="market_close",
            default_stale_hours=24,
        )
        cat_mf = AssetCategory(
            code=f"IN_MF_A15_{o1_id.hex[:6]}",
            name="Indian MF A15",
            asset_group="mutual_fund",
            default_allows_fractional=True,
            default_quantity_scale=4,
            default_valuation_basis="market_close",
            default_stale_hours=24,
        )
        cat_vda = AssetCategory(
            code=f"VDA_A15_{o1_id.hex[:6]}",
            name="Crypto VDA A15",
            asset_group="crypto",
            default_allows_fractional=True,
            default_quantity_scale=8,
            default_valuation_basis="market_close",
            default_stale_hours=24,
        )
        s.add_all([a_f1, a_f2, cat_eq, cat_mf, cat_vda])
        await s.flush()

        eq_parent = FinancialInstrument(
            category_id=cat_eq.id,
            canonical_symbol=f"EQP_{o1_id.hex[:6]}",
            name="Parent Equity A15",
            exchange_code="NSE",
            currency="INR",
            country_code="IN",
            allows_fractional=False,
            quantity_scale=0,
            valuation_basis="market_close",
        )
        eq_child = FinancialInstrument(
            category_id=cat_eq.id,
            canonical_symbol=f"EQC_{o1_id.hex[:6]}",
            name="Child Equity A15",
            exchange_code="NSE",
            currency="INR",
            country_code="IN",
            allows_fractional=False,
            quantity_scale=0,
            valuation_basis="market_close",
        )
        debt_50aa = FinancialInstrument(
            category_id=cat_mf.id,
            canonical_symbol=f"D50AA_{o1_id.hex[:6]}",
            name="Debt MF 50AA",
            exchange_code="AMFI",
            currency="INR",
            country_code="IN",
            allows_fractional=True,
            quantity_scale=4,
            valuation_basis="market_close",
            metadata_json={"tax_asset_class": "specified_debt_mf_50aa"},
        )
        vda_inst = FinancialInstrument(
            category_id=cat_vda.id,
            canonical_symbol=f"BTC_{o1_id.hex[:6]}",
            name="Bitcoin A15",
            exchange_code="CRYPTO",
            currency="INR",
            country_code="IN",
            allows_fractional=True,
            quantity_scale=8,
            valuation_basis="market_close",
        )
        s.add_all([eq_parent, eq_child, debt_50aa, vda_inst])
        await s.commit()

    def _hdr(uid: UUID, role: str, sid: UUID) -> dict[str, str]:
        tok, _ = create_access_token(
            user_id=uid, session_id=sid, role=role, secret_key=TEST_JWT_SECRET
        )
        return {"Authorization": f"Bearer {tok}"}

    return {
        "o1_hdr": _hdr(o1_id, "owner", o1_sess),
        "v_hdr": _hdr(v_id, "viewer", v_sess),
        "o2_hdr": _hdr(o2_id, "owner", o2_sess),
        "o1_id": o1_id,
        "p1_id": p1.id,
        "pv_id": pv.id,
        "a_f1_id": a_f1.id,
        "a_f2_id": a_f2.id,
        "eq_parent_id": eq_parent.id,
        "eq_child_id": eq_child.id,
        "debt_50aa_id": debt_50aa.id,
        "vda_id": vda_inst.id,
    }


async def test_a15_end_to_end_cross_stage_consistency_and_wac_isolation_pg(
    db_engine: AsyncEngine,
) -> None:
    """Audit end-to-end A1.1-A1.4 consistency: 112A demerger, 50AA debt, VDA, folio isolation, and WAC intact."""
    ctx = await _seed_a15_audit_context(db_engine)
    o1_hdr = ctx["o1_hdr"]
    o1_id = ctx["o1_id"]
    p1_id = ctx["p1_id"]
    a_f1_id = ctx["a_f1_id"]
    a_f2_id = ctx["a_f2_id"]
    eq_parent_id = ctx["eq_parent_id"]
    eq_child_id = ctx["eq_child_id"]
    debt_50aa_id = ctx["debt_50aa_id"]
    vda_id = ctx["vda_id"]
    assert isinstance(o1_hdr, dict)
    assert isinstance(o1_id, UUID)
    assert isinstance(p1_id, UUID)
    assert isinstance(a_f1_id, UUID)
    assert isinstance(a_f2_id, UUID)
    assert isinstance(eq_parent_id, UUID)
    assert isinstance(eq_child_id, UUID)
    assert isinstance(debt_50aa_id, UUID)
    assert isinstance(vda_id, UUID)

    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as s:
        poster = PostingService(s)
        ca_evt_svc = CorporateActionEventService(s)
        ca_app_svc = CorporateActionApplicationService(s)

        await poster.post_transaction(
            PostTransactionCommand(
                user_id=o1_id,
                portfolio_id=p1_id,
                account_id=a_f1_id,
                txn_type=TxnType.DEPOSIT,
                trade_date=date(2016, 1, 1),
                settlement_date=date(2016, 1, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2016, 1, 1, 9, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("200000"),
                net_amount=Decimal("200000"),
                is_external_cash_flow=True,
                source_type=SourceType.MANUAL,
                idempotency_key="a15-dep",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("200000"), "INR"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("200000"), "INR"),
                ),
            )
        )
        # 1. Pre-2018 Equity BUY (10 @ 100 = 1000) -> DEMERGER 0.30 -> SELL 10 child @ 100 (Sec 112A LTCG gain = 400)
        b_eq = await poster.post_transaction(
            PostTransactionCommand(
                user_id=o1_id,
                portfolio_id=p1_id,
                account_id=a_f1_id,
                txn_type=TxnType.BUY,
                trade_date=date(2017, 5, 10),
                settlement_date=date(2017, 5, 10),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2017, 5, 10, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("1000"),
                net_amount=Decimal("1000"),
                source_type=SourceType.MANUAL,
                idempotency_key="a15-b-eq",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("1000"),
                        "INR",
                        instrument_id=eq_parent_id,
                        quantity=Decimal("10"),
                        unit_price=Decimal("100"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("1000"), "INR"),
                ),
            )
        )
        ca_dem = await ca_evt_svc.create_event(
            user_id=o1_id,
            req=CreateCorporateActionRequest(
                instrument_id=eq_parent_id,
                target_instrument_id=eq_child_id,
                action_type=CorporateActionType.DEMERGER,
                ex_date=date(2024, 5, 1),
                ratio_numerator=Decimal("1"),
                ratio_denominator=Decimal("1"),
                cost_allocation_ratio=Decimal("0.30"),
                source_type="manual",
                external_event_key=f"A15-DEM-{o1_id.hex[:8]}",
                event_status=CorporateActionEventStatus.VERIFIED,
            ),
        )
        p_dem = await ca_app_svc.preview_application(
            user_id=o1_id,
            portfolio_id=p1_id,
            corporate_action_id=ca_dem.id,
            req=PreviewCorporateActionRequest(account_id=a_f1_id),
        )
        await ca_app_svc.approve_application(
            user_id=o1_id,
            portfolio_id=p1_id,
            application_id=p_dem.id,
            req=ApproveCorporateActionRequest(preview_sha256=p_dem.preview_sha256 or ""),
        )
        await ca_app_svc.apply_application(
            user_id=o1_id,
            portfolio_id=p1_id,
            application_id=p_dem.id,
            req=ApplyCorporateActionRequest(preview_sha256=p_dem.preview_sha256 or ""),
        )
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=o1_id,
                portfolio_id=p1_id,
                account_id=a_f1_id,
                txn_type=TxnType.SELL,
                trade_date=date(2025, 6, 1),
                settlement_date=date(2025, 6, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2025, 6, 1, 11, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("1000"),
                net_amount=Decimal("1000"),
                source_type=SourceType.MANUAL,
                idempotency_key="a15-s-child",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("1000"), "INR"),
                    JournalLegInput(
                        "ASSET_POSITION",
                        "CREDIT",
                        Decimal("1000"),
                        "INR",
                        instrument_id=eq_child_id,
                        quantity=Decimal("10"),
                        unit_price=Decimal("100"),
                    ),
                ),
            )
        )

        # 2. Folio A vs Folio B isolation + Sec 50AA debt MF (acquired 2023-05-01, sold >24m later -> still STCG)
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=o1_id,
                portfolio_id=p1_id,
                account_id=a_f1_id,
                txn_type=TxnType.BUY,
                trade_date=date(2023, 5, 1),
                settlement_date=date(2023, 5, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2023, 5, 1, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("1000"),
                net_amount=Decimal("1000"),
                source_type=SourceType.MANUAL,
                idempotency_key="a15-b-50aa-f1",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("1000"),
                        "INR",
                        instrument_id=debt_50aa_id,
                        quantity=Decimal("10"),
                        unit_price=Decimal("100"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("1000"), "INR"),
                ),
            )
        )
        # Folio B has a separate deposit & lot that must NOT be touched by Folio A's sale
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=o1_id,
                portfolio_id=p1_id,
                account_id=a_f2_id,
                txn_type=TxnType.DEPOSIT,
                trade_date=date(2023, 5, 1),
                settlement_date=date(2023, 5, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2023, 5, 1, 9, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("1000"),
                net_amount=Decimal("1000"),
                is_external_cash_flow=True,
                source_type=SourceType.MANUAL,
                idempotency_key="a15-dep-f2",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("1000"), "INR"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("1000"), "INR"),
                ),
            )
        )
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=o1_id,
                portfolio_id=p1_id,
                account_id=a_f2_id,
                txn_type=TxnType.BUY,
                trade_date=date(2023, 5, 2),
                settlement_date=date(2023, 5, 2),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2023, 5, 2, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("500"),
                net_amount=Decimal("500"),
                source_type=SourceType.MANUAL,
                idempotency_key="a15-b-50aa-f2",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("500"),
                        "INR",
                        instrument_id=debt_50aa_id,
                        quantity=Decimal("5"),
                        unit_price=Decimal("100"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("500"), "INR"),
                ),
            )
        )
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=o1_id,
                portfolio_id=p1_id,
                account_id=a_f1_id,
                txn_type=TxnType.SELL,
                trade_date=date(2025, 6, 15),
                settlement_date=date(2025, 6, 15),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2025, 6, 15, 11, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("1300"),
                net_amount=Decimal("1300"),
                source_type=SourceType.MANUAL,
                idempotency_key="a15-s-50aa-f1",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("1300"), "INR"),
                    JournalLegInput(
                        "ASSET_POSITION",
                        "CREDIT",
                        Decimal("1300"),
                        "INR",
                        instrument_id=debt_50aa_id,
                        quantity=Decimal("10"),
                        unit_price=Decimal("130"),
                    ),
                ),
            )
        )

        # 3. Crypto VDA -> VDA_FLAT gain = 500
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=o1_id,
                portfolio_id=p1_id,
                account_id=a_f1_id,
                txn_type=TxnType.BUY,
                trade_date=date(2024, 1, 1),
                settlement_date=date(2024, 1, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2024, 1, 1, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("2000"),
                net_amount=Decimal("2000"),
                source_type=SourceType.MANUAL,
                idempotency_key="a15-b-vda",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("2000"),
                        "INR",
                        instrument_id=vda_id,
                        quantity=Decimal("1"),
                        unit_price=Decimal("2000"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("2000"), "INR"),
                ),
            )
        )
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=o1_id,
                portfolio_id=p1_id,
                account_id=a_f1_id,
                txn_type=TxnType.SELL,
                trade_date=date(2025, 6, 20),
                settlement_date=date(2025, 6, 20),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2025, 6, 20, 11, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("2500"),
                net_amount=Decimal("2500"),
                source_type=SourceType.MANUAL,
                idempotency_key="a15-s-vda",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("2500"), "INR"),
                    JournalLegInput(
                        "ASSET_POSITION",
                        "CREDIT",
                        Decimal("2500"),
                        "INR",
                        instrument_id=vda_id,
                        quantity=Decimal("1"),
                        unit_price=Decimal("2500"),
                    ),
                ),
            )
        )

        # Snapshot WAC positions before tax-lot rebuild
        wac_before = {
            (r.account_id, r.instrument_id): (r.quantity, r.cost_basis_base)
            for r in (
                await s.execute(
                    select(PositionSnapshot).where(
                        PositionSnapshot.portfolio_id == p1_id,
                        PositionSnapshot.is_latest.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        }
        await s.commit()

    app = create_app(settings=make_test_settings())
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            base = f"{_PREFIX}/portfolios/{p1_id}/tax-lots"

            # First rebuild with Sec 112A evidence
            r1 = await client.post(
                f"{base}/rebuild",
                headers=o1_hdr,
                json={
                    "sec_112a_evidence": {
                        str(b_eq.transaction_id): {
                            "eligible": True,
                            "fmv_2018_01_31_base": "200",
                            "provenance_note": "A15 STT verified",
                        }
                    }
                },
            )
            assert r1.status_code == 200

            # Second rebuild WITHOUT sec_112a_evidence must reproduce identical 112A grandfathering from TaxLotEvidence
            r2 = await client.post(f"{base}/rebuild", headers=o1_hdr, json={})
            assert r2.status_code == 200

            r_sum = await client.get(f"{base}/summary", headers=o1_hdr)
            assert r_sum.status_code == 200
            sd = r_sum.json()["data"]
            assert Decimal(sd["ltcg_realized_gain_base"]) == Decimal("400")
            assert Decimal(sd["stcg_realized_gain_base"]) == Decimal("300")
            assert Decimal(sd["vda_realized_gain_base"]) == Decimal("500")
            assert Decimal(sd["total_realized_gain_base"]) == Decimal("1200")
            assert sd["sec_112a_grandfathered_count"] == 1

            # Verify Folio B lot remained completely untouched
            r_f2 = await client.get(
                f"{base}?account_id={a_f2_id}&include_closed=false", headers=o1_hdr
            )
            assert r_f2.status_code == 200
            f2_lots = r_f2.json()["data"]
            assert len(f2_lots) == 1
            assert f2_lots[0]["folio_key"] == "FOL-B"
            assert Decimal(f2_lots[0]["remaining_qty"]) == Decimal("5")

    # Verify WAC PositionSnapshot was untouched by tax-lot rebuilds
    async with factory() as s:
        wac_after = {
            (r.account_id, r.instrument_id): (r.quantity, r.cost_basis_base)
            for r in (
                await s.execute(
                    select(PositionSnapshot).where(
                        PositionSnapshot.portfolio_id == p1_id,
                        PositionSnapshot.is_latest.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        }
        assert wac_after == wac_before


async def test_a15_concurrency_atomicity_and_security_matrix_pg(
    db_engine: AsyncEngine,
) -> None:
    """Audit concurrent rebuild serialization, failed-run isolation, and full RBAC/ownership matrix."""
    ctx = await _seed_a15_audit_context(db_engine)
    o1_hdr = ctx["o1_hdr"]
    v_hdr = ctx["v_hdr"]
    o2_hdr = ctx["o2_hdr"]
    o1_id = ctx["o1_id"]
    p1_id = ctx["p1_id"]
    pv_id = ctx["pv_id"]
    a_f1_id = ctx["a_f1_id"]
    eq_parent_id = ctx["eq_parent_id"]
    assert isinstance(o1_hdr, dict)
    assert isinstance(v_hdr, dict)
    assert isinstance(o2_hdr, dict)
    assert isinstance(o1_id, UUID)
    assert isinstance(p1_id, UUID)
    assert isinstance(pv_id, UUID)
    assert isinstance(a_f1_id, UUID)
    assert isinstance(eq_parent_id, UUID)

    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        poster = PostingService(s)
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=o1_id,
                portfolio_id=p1_id,
                account_id=a_f1_id,
                txn_type=TxnType.DEPOSIT,
                trade_date=date(2024, 1, 1),
                settlement_date=date(2024, 1, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2024, 1, 1, 9, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("10000"),
                net_amount=Decimal("10000"),
                is_external_cash_flow=True,
                source_type=SourceType.MANUAL,
                idempotency_key="a15-c-dep",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("10000"), "INR"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("10000"), "INR"),
                ),
            )
        )
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=o1_id,
                portfolio_id=p1_id,
                account_id=a_f1_id,
                txn_type=TxnType.BUY,
                trade_date=date(2024, 2, 1),
                settlement_date=date(2024, 2, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2024, 2, 1, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("1000"),
                net_amount=Decimal("1000"),
                source_type=SourceType.MANUAL,
                idempotency_key="a15-c-buy",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("1000"),
                        "INR",
                        instrument_id=eq_parent_id,
                        quantity=Decimal("10"),
                        unit_price=Decimal("100"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("1000"), "INR"),
                ),
            )
        )
        # Seed a FAILED rebuild run to verify explicit rebuild_run_id rejects non-COMPLETED runs
        failed_run = TaxLotRebuildRun(
            id=uuid4(),
            user_id=o1_id,
            portfolio_id=p1_id,
            tax_rule_version="in_2025_v1",
            jurisdiction="IN",
            trigger_reason="simulated_failed_run",
            status="FAILED",
            lot_count=0,
            disposal_count=0,
            computed_at=datetime.now(timezone.utc),
        )
        s.add(failed_run)
        await s.commit()

    app = create_app(settings=make_test_settings())
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            base_p1 = f"{_PREFIX}/portfolios/{p1_id}/tax-lots"
            base_pv = f"{_PREFIX}/portfolios/{pv_id}/tax-lots"

            # Concurrent rebuilds serialize cleanly under portfolio lock
            r_a, r_b = await asyncio.gather(
                client.post(f"{base_p1}/rebuild", headers=o1_hdr, json={}),
                client.post(f"{base_p1}/rebuild", headers=o1_hdr, json={}),
            )
            assert r_a.status_code == 200
            assert r_b.status_code == 200

            # Latest open lots remain exact (single lot of 10 units)
            r_lots = await client.get(base_p1, headers=o1_hdr)
            assert r_lots.status_code == 200
            assert len(r_lots.json()["data"]) == 1
            assert Decimal(r_lots.json()["data"][0]["remaining_qty"]) == Decimal("10")

            # Explicit FAILED run ID is rejected with 404
            assert (
                await client.get(f"{base_p1}?rebuild_run_id={failed_run.id}", headers=o1_hdr)
            ).status_code == 404
            assert (
                await client.get(f"{base_p1}/summary?rebuild_run_id={failed_run.id}", headers=o1_hdr)
            ).status_code == 404

            # Full RBAC & ownership matrix
            assert (await client.post(f"{base_pv}/rebuild", headers=v_hdr, json={})).status_code == 403
            assert (await client.get(base_pv, headers=v_hdr)).status_code == 200
            assert (await client.get(base_p1, headers=v_hdr)).status_code == 404
            assert (await client.get(base_p1, headers=o2_hdr)).status_code == 404
            assert (await client.post(f"{base_p1}/rebuild", headers=o2_hdr, json={})).status_code == 404
            assert (await client.get(base_p1)).status_code == 401


async def test_a15_failed_rebuild_atomicity_preserves_prior_projection_pg(
    db_engine: AsyncEngine,
) -> None:
    """Audit failed-rebuild atomicity: mid-replay failure leaves no partial lots and preserves prior projection."""
    ctx = await _seed_a15_audit_context(db_engine)
    o1_hdr = ctx["o1_hdr"]
    o1_id = ctx["o1_id"]
    p1_id = ctx["p1_id"]
    a_f1_id = ctx["a_f1_id"]
    eq_parent_id = ctx["eq_parent_id"]
    assert isinstance(o1_hdr, dict)
    assert isinstance(o1_id, UUID)
    assert isinstance(p1_id, UUID)
    assert isinstance(a_f1_id, UUID)
    assert isinstance(eq_parent_id, UUID)

    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        poster = PostingService(s)
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=o1_id,
                portfolio_id=p1_id,
                account_id=a_f1_id,
                txn_type=TxnType.DEPOSIT,
                trade_date=date(2024, 1, 1),
                settlement_date=date(2024, 1, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2024, 1, 1, 9, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("10000"),
                net_amount=Decimal("10000"),
                is_external_cash_flow=True,
                source_type=SourceType.MANUAL,
                idempotency_key="a15-fail-dep",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("10000"), "INR"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("10000"), "INR"),
                ),
            )
        )
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=o1_id,
                portfolio_id=p1_id,
                account_id=a_f1_id,
                txn_type=TxnType.BUY,
                trade_date=date(2024, 2, 1),
                settlement_date=date(2024, 2, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2024, 2, 1, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("1000"),
                net_amount=Decimal("1000"),
                source_type=SourceType.MANUAL,
                idempotency_key="a15-fail-buy",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("1000"),
                        "INR",
                        instrument_id=eq_parent_id,
                        quantity=Decimal("10"),
                        unit_price=Decimal("100"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("1000"), "INR"),
                ),
            )
        )
        await s.commit()

    app = create_app(settings=make_test_settings())
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            base = f"{_PREFIX}/portfolios/{p1_id}/tax-lots"

            # 1. Baseline successful rebuild
            r_ok = await client.post(f"{base}/rebuild", headers=o1_hdr, json={})
            assert r_ok.status_code == 200
            baseline_run_id = r_ok.json()["data"]["rebuild_run_id"]

            # 2. Post a valid partial SELL (creates a disposal mid-replay) followed by an uncorrelated internal TRANSFER_OUT (fails mid-replay)
            async with factory() as s:
                poster2 = PostingService(s)
                await poster2.post_transaction(
                    PostTransactionCommand(
                        user_id=o1_id,
                        portfolio_id=p1_id,
                        account_id=a_f1_id,
                        txn_type=TxnType.SELL,
                        trade_date=date(2024, 2, 15),
                        settlement_date=date(2024, 2, 15),
                        settlement_status=SettlementStatus.CONFIRMED,
                        effective_at=datetime(2024, 2, 15, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("360"),
                        net_amount=Decimal("360"),
                        source_type=SourceType.MANUAL,
                        idempotency_key="a15-fail-partial-sell",
                        legs=(
                            JournalLegInput("CASH", "DEBIT", Decimal("360"), "INR"),
                            JournalLegInput(
                                "ASSET_POSITION",
                                "CREDIT",
                                Decimal("360"),
                                "INR",
                                instrument_id=eq_parent_id,
                                quantity=Decimal("3"),
                                unit_price=Decimal("120"),
                            ),
                        ),
                    )
                )
                await poster2.post_transaction(
                    PostTransactionCommand(
                        user_id=o1_id,
                        portfolio_id=p1_id,
                        account_id=a_f1_id,
                        txn_type=TxnType.TRANSFER_OUT,
                        trade_date=date(2024, 3, 1),
                        settlement_date=date(2024, 3, 1),
                        settlement_status=SettlementStatus.CONFIRMED,
                        effective_at=datetime(2024, 3, 1, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("200"),
                        net_amount=Decimal("200"),
                        source_type=SourceType.MANUAL,
                        idempotency_key="a15-fail-tout",
                        correlation_id=None,
                        legs=(
                            JournalLegInput(
                                "ASSET_POSITION",
                                "CREDIT",
                                Decimal("200"),
                                "INR",
                                instrument_id=eq_parent_id,
                                quantity=Decimal("2"),
                                unit_price=Decimal("100"),
                            ),
                            JournalLegInput("COST_BASIS_CLEARING", "DEBIT", Decimal("200"), "INR"),
                        ),
                    )
                )
                await s.commit()

            # 3. Rebuild fails with 422 and rolls back cleanly (both lots and partial-sell disposals)
            r_fail = await client.post(f"{base}/rebuild", headers=o1_hdr, json={})
            assert r_fail.status_code == 422

            # 4. Prior completed projection remains intact and no partial lots or disposals were persisted
            r_lots = await client.get(base, headers=o1_hdr)
            assert r_lots.status_code == 200
            lots = r_lots.json()["data"]
            assert len(lots) == 1
            assert lots[0]["rebuild_run_id"] == baseline_run_id
            assert Decimal(lots[0]["remaining_qty"]) == Decimal("10")

            r_disps = await client.get(f"{base}/disposals", headers=o1_hdr)
            assert r_disps.status_code == 200
            assert r_disps.json()["data"] == []

            r_sum = await client.get(f"{base}/summary", headers=o1_hdr)
            assert r_sum.status_code == 200
            assert r_sum.json()["data"]["rebuild_run_id"] == baseline_run_id
            assert r_sum.json()["data"]["open_lot_count"] == 1
            assert r_sum.json()["data"]["disposal_count"] == 0

    async with factory() as s:
        db_lots = list(
            (await s.execute(select(TaxLot).where(TaxLot.portfolio_id == p1_id)))
            .scalars()
            .all()
        )
        db_disposals = list(
            (await s.execute(select(TaxLotDisposal).where(TaxLotDisposal.portfolio_id == p1_id)))
            .scalars()
            .all()
        )
        assert len(db_lots) == 1
        assert str(db_lots[0].rebuild_run_id) == baseline_run_id
        assert db_disposals == []

