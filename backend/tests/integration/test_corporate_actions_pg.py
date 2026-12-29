"""PostgreSQL 18 integration tests for Task 3.2 Phase 4 Corporate Actions Engine."""

from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from app.accounting.errors import (
    ImmutableRecordError,
    InvalidFinancialValueError,
    StaleCorporateActionPreviewError,
)
from app.accounting.schemas.corporate_actions import (
    AmendCorporateActionRequest,
    ApplyCorporateActionRequest,
    ApproveCorporateActionRequest,
    CorporateActionApplicationOutput,
    CreateCorporateActionRequest,
    PreviewCorporateActionRequest,
    ReverseCorporateActionRequest,
)
from app.accounting.services.corporate_action_service import (
    CorporateActionApplicationService,
    CorporateActionEventService,
)
from app.accounting.types import CorporateActionEventStatus, CorporateActionType
from app.core.audit import verify_audit_chain
from app.db.models.accounting import (
    AssetCategory,
    CashBalance,
    CurrencyExchangeRate,
    DividendRecord,
    FinancialInstrument,
    InstrumentIdentifier,
    PositionSnapshot,
    ReconciliationRecord,
)
from app.main import create_app
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import DEFAULT_TEST_DB_URL, make_test_settings
from tests.integration.test_accounting_api import _seed_owner_and_viewer

pytestmark = pytest.mark.integration

_PREFIX = "/api/v1"


async def _setup_portfolio_and_position(
    client: AsyncClient, owner_hdr: dict[str, str], inst_id: UUID
) -> tuple[str, str, str]:
    p_id = (
        await client.post(
            f"{_PREFIX}/portfolios",
            headers=owner_hdr,
            json={"name": "CAPort", "base_currency": "INR", "is_default": True},
        )
    ).json()["data"]["id"]
    a1_id = (
        await client.post(
            f"{_PREFIX}/portfolios/{p_id}/accounts",
            headers=owner_hdr,
            json={"account_type": "demat_equity", "institution_name": "Groww", "label": "Groww1", "base_currency": "INR"},
        )
    ).json()["data"]["id"]
    a2_id = (
        await client.post(
            f"{_PREFIX}/portfolios/{p_id}/accounts",
            headers=owner_hdr,
            json={"account_type": "demat_equity", "institution_name": "Zerodha", "label": "Zerodha1", "base_currency": "INR"},
        )
    ).json()["data"]["id"]

    # Deposit 50,000 and buy 10 shares @ 1,000 = 10,000 on 2026-12-10 in a1.
    for key, acct, txn_type, legs, gross in (
        (
            "dep-a1", a1_id, "DEPOSIT",
            [
                {"entry_account_type": "CASH", "direction": "DEBIT", "amount": "50000", "currency": "INR"},
                {"entry_account_type": "EXTERNAL_CAPITAL", "direction": "CREDIT", "amount": "50000", "currency": "INR"},
            ],
            "50000",
        ),
        (
            "buy-a1", a1_id, "BUY",
            [
                {"entry_account_type": "ASSET_POSITION", "direction": "DEBIT", "amount": "10000", "currency": "INR", "instrument_id": str(inst_id), "quantity": "10"},
                {"entry_account_type": "CASH", "direction": "CREDIT", "amount": "10000", "currency": "INR"},
            ],
            "10000",
        ),
    ):
        r = await client.post(
            f"{_PREFIX}/portfolios/{p_id}/transactions",
            headers=owner_hdr,
            json={
                "account_id": acct,
                "txn_type": txn_type,
                "trade_date": "2026-12-10",
                "settlement_date": "2026-12-10",
                "settlement_status": "CONFIRMED",
                "effective_at": "2026-12-10T10:00:00Z",
                "currency": "INR",
                "gross_amount": gross,
                "net_amount": gross,
                "is_external_cash_flow": txn_type == "DEPOSIT",
                "source_type": "manual",
                "idempotency_key": key,
                "legs": legs,
            },
        )
        assert r.status_code == 201

    return p_id, a1_id, a2_id


async def test_corporate_action_api_split_dividend_demerger_and_reversal(
    db_engine: AsyncEngine,
) -> None:
    owner_hdr, viewer_hdr, inst_id = await _seed_owner_and_viewer(db_engine)
    app = create_app(make_test_settings())
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    # Seed a resulting demerger instrument.
    res_inst_id = uuid4()
    async with factory() as session:
        async with session.begin():
            eq_cat = (await session.execute(select(AssetCategory).where(AssetCategory.code == "IN_EQUITY"))).scalar_one()
            session.add(
                FinancialInstrument(
                    id=res_inst_id,
                    category_id=eq_cat.id,
                    canonical_symbol="INFY_NEW",
                    name="Infosys SpinCo",
                    exchange_code="NSE",
                    currency="INR",
                    allows_fractional=False,
                    quantity_scale=0,
                    valuation_basis="market_close",
                    allows_short=False,
                    is_active=True,
                )
            )

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            p_id, a1_id, a2_id = await _setup_portfolio_and_position(client, owner_hdr, inst_id)

            # 1. Viewer cannot create corporate action (403).
            r_v = await client.post(
                f"{_PREFIX}/corporate-actions",
                headers=viewer_hdr,
                json={
                    "instrument_id": str(inst_id),
                    "action_type": "SPLIT",
                    "ex_date": "2026-12-20",
                    "ratio_numerator": "5",
                    "ratio_denominator": "1",
                    "external_event_key": "viewer-split",
                },
            )
            assert r_v.status_code == 403

            # 2. Create 5:1 SPLIT, amend before apply (version 1 -> 2), then preview/approve/apply on a1.
            ca_res = await client.post(
                f"{_PREFIX}/corporate-actions",
                headers=owner_hdr,
                json={
                    "instrument_id": str(inst_id),
                    "action_type": "SPLIT",
                    "ex_date": "2026-12-20",
                    "ratio_numerator": "2",
                    "ratio_denominator": "1",
                    "external_event_key": "infy-split-2026",
                    "event_status": "verified",
                },
            )
            assert ca_res.status_code == 201
            ca_id = ca_res.json()["data"]["id"]

            amend_res = await client.patch(
                f"{_PREFIX}/corporate-actions/{ca_id}",
                headers=owner_hdr,
                json={"ratio_numerator": "5"},
            )
            assert amend_res.status_code == 200
            assert amend_res.json()["data"]["event_version"] == 2

            # Zero-holding account a2 -> SKIPPED_INELIGIBLE.
            skip_res = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/{ca_id}/preview",
                headers=owner_hdr,
                json={"account_id": a2_id},
            )
            assert skip_res.status_code == 200
            assert skip_res.json()["data"]["application_status"] == "SKIPPED_INELIGIBLE"

            # Preview a1 -> 10 * 5 = 50 shares.
            prev = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/{ca_id}/preview",
                headers=owner_hdr,
                json={"account_id": a1_id},
            )
            assert prev.status_code == 200
            app_id = prev.json()["data"]["id"]
            sha = prev.json()["data"]["preview_sha256"]
            assert prev.json()["data"]["calculated_new_qty"] == "50.000000000000"

            # Cross-user read returns 404; viewer write returns 403.
            assert (
                await client.get(
                    f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{app_id}",
                    headers=viewer_hdr,
                )
            ).status_code == 404
            assert (
                await client.post(
                    f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{app_id}/approve",
                    headers=viewer_hdr,
                    json={"preview_sha256": sha},
                )
            ).status_code == 403

            # Wrong preview hash -> 409 STALE_CORPORATE_ACTION_PREVIEW.
            stale = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{app_id}/approve",
                headers=owner_hdr,
                json={"preview_sha256": "0" * 64},
            )
            assert stale.status_code == 409
            assert stale.json()["error"]["code"] == "STALE_CORPORATE_ACTION_PREVIEW"

            # Approve & Apply.
            appr = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{app_id}/approve",
                headers=owner_hdr,
                json={"preview_sha256": sha},
            )
            assert appr.status_code == 200
            assert appr.json()["data"]["application_status"] == "APPROVED"

            appl = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{app_id}/apply",
                headers=owner_hdr,
                json={"preview_sha256": sha},
            )
            assert appl.status_code == 200
            assert appl.json()["data"]["application_status"] == "APPLIED"

            # Amending after APPLIED is blocked (409); supersede succeeds.
            assert (
                await client.patch(
                    f"{_PREFIX}/corporate-actions/{ca_id}",
                    headers=owner_hdr,
                    json={"ratio_numerator": "10"},
                )
            ).status_code == 409

            pos = (await client.get(f"{_PREFIX}/portfolios/{p_id}/positions", headers=owner_hdr)).json()["data"]
            assert pos[0]["quantity"] == "50.000000000000"
            assert pos[0]["cost_basis_base"] == "10000.000000"

            # 3. Reverse SPLIT -> position returns to 10 shares, 10,000 cost basis; duplicate reversal -> 409.
            rev = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{app_id}/reverse",
                headers=owner_hdr,
                json={"notes": "Revert split"},
            )
            assert rev.status_code == 200
            assert rev.json()["data"]["application_status"] == "REVERSED"

            assert (
                await client.post(
                    f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{app_id}/reverse",
                    headers=owner_hdr,
                    json={"notes": "Again"},
                )
            ).status_code == 409

            pos_rev = (await client.get(f"{_PREFIX}/portfolios/{p_id}/positions", headers=owner_hdr)).json()["data"]
            assert pos_rev[0]["quantity"] == "10.000000000000"
            assert pos_rev[0]["cost_basis_base"] == "10000.000000"

            # 4. Cash DIVIDEND with TDS -> creates DividendRecord and updates cash.
            div_ca = (
                await client.post(
                    f"{_PREFIX}/corporate-actions",
                    headers=owner_hdr,
                    json={
                        "instrument_id": str(inst_id),
                        "action_type": "DIVIDEND",
                        "ex_date": "2026-12-22",
                        "pay_date": "2026-12-24",
                        "cash_per_unit": "10",
                        "currency": "INR",
                        "external_event_key": "infy-div-2026",
                        "event_status": "verified",
                    },
                )
            ).json()["data"]["id"]
            div_prev = (
                await client.post(
                    f"{_PREFIX}/portfolios/{p_id}/corporate-actions/{div_ca}/preview",
                    headers=owner_hdr,
                    json={"account_id": a1_id, "tax_withheld": "10"},
                )
            ).json()["data"]
            await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{div_prev['id']}/approve",
                headers=owner_hdr,
                json={"preview_sha256": div_prev["preview_sha256"]},
            )
            div_appl = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{div_prev['id']}/apply",
                headers=owner_hdr,
                json={"preview_sha256": div_prev["preview_sha256"], "tax_withheld": "10"},
            )
            assert div_appl.status_code == 200

            # 5. 70:30 DEMERGER -> preserves total 10,000 cost basis across parent (7,000) and SpinCo (3,000).
            dem_ca = (
                await client.post(
                    f"{_PREFIX}/corporate-actions",
                    headers=owner_hdr,
                    json={
                        "instrument_id": str(inst_id),
                        "target_instrument_id": str(res_inst_id),
                        "action_type": "DEMERGER",
                        "ex_date": "2026-12-26",
                        "ratio_numerator": "1",
                        "ratio_denominator": "1",
                        "cost_allocation_ratio": "0.30",
                        "external_event_key": "infy-demerger-2026",
                        "event_status": "verified",
                    },
                )
            ).json()["data"]["id"]
            dem_prev = (
                await client.post(
                    f"{_PREFIX}/portfolios/{p_id}/corporate-actions/{dem_ca}/preview",
                    headers=owner_hdr,
                    json={"account_id": a1_id},
                )
            ).json()["data"]
            await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{dem_prev['id']}/approve",
                headers=owner_hdr,
                json={"preview_sha256": dem_prev["preview_sha256"]},
            )
            dem_appl = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{dem_prev['id']}/apply",
                headers=owner_hdr,
                json={"preview_sha256": dem_prev["preview_sha256"]},
            )
            assert dem_appl.status_code == 200

            pos_dem = (await client.get(f"{_PREFIX}/portfolios/{p_id}/positions", headers=owner_hdr)).json()["data"]
            costs_by_inst = {UUID(p["instrument_id"]): Decimal(p["cost_basis_base"]) for p in pos_dem}
            assert costs_by_inst[inst_id] == Decimal("7000.000000")
            assert costs_by_inst[res_inst_id] == Decimal("3000.000000")

    async with factory() as session:
        divs = (await session.execute(select(DividendRecord))).scalars().all()
        assert len(divs) == 1
        assert divs[0].gross_amount == Decimal("100.000000")
        assert divs[0].net_amount == Decimal("90.000000")
        assert (await verify_audit_chain(session)).valid is True


async def test_ca_concurrent_for_share_lock_duplicate_skip_failure_retry_and_symbol_change(
    db_engine: AsyncEngine,
) -> None:
    """Verify real PG18 FOR SHARE vs FOR UPDATE lock order, SKIPPED_DUPLICATE, FAILED/retry, and identifier rotation."""
    owner_hdr, _viewer_hdr, inst_id = await _seed_owner_and_viewer(db_engine)
    app = create_app(make_test_settings())
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            p_id_s, a1_id_s, _ = await _setup_portfolio_and_position(client, owner_hdr, inst_id)
            p_id, a1_id = UUID(p_id_s), UUID(a1_id_s)

            # Seed an existing external BONUS on 2026-12-20 -> matching BONUS CA must be SKIPPED_DUPLICATE.
            r_ext_bonus = await client.post(
                f"{_PREFIX}/portfolios/{p_id_s}/transactions",
                headers=owner_hdr,
                json={
                    "account_id": a1_id_s,
                    "txn_type": "BONUS",
                    "trade_date": "2026-12-20",
                    "settlement_date": "2026-12-20",
                    "settlement_status": "CONFIRMED",
                    "effective_at": "2026-12-20T10:00:00Z",
                    "currency": "INR",
                    "gross_amount": "0",
                    "net_amount": "0",
                    "source_type": "groww_csv",
                    "idempotency_key": "ext-bonus-1",
                    "legs": [
                        {"entry_account_type": "ASSET_POSITION", "direction": "CREDIT", "amount": "10000", "currency": "INR", "instrument_id": str(inst_id), "quantity": "10"},
                        {"entry_account_type": "ASSET_POSITION", "direction": "DEBIT", "amount": "10000", "currency": "INR", "instrument_id": str(inst_id), "quantity": "20"},
                    ],
                },
            )
            assert r_ext_bonus.status_code == 201, r_ext_bonus.text

    async with factory() as session:
        async with session.begin():
            owner_id = (await session.execute(text("SELECT user_id FROM portfolios WHERE id = :pid"), {"pid": p_id})).scalar_one()
            evt_svc = CorporateActionEventService(session)
            dup_ca = await evt_svc.create_event(
                user_id=owner_id,
                req=CreateCorporateActionRequest(
                    instrument_id=inst_id,
                    action_type=CorporateActionType.BONUS,
                    ex_date=date(2026, 12, 20),
                    ratio_numerator=Decimal("1"),
                    ratio_denominator=Decimal("1"),
                    external_event_key="dup-bonus-evt",
                    event_status=CorporateActionEventStatus.VERIFIED,
                ),
            )
            app_svc = CorporateActionApplicationService(session)
            dup_app = await app_svc.preview_application(
                user_id=owner_id,
                portfolio_id=p_id,
                corporate_action_id=dup_ca.id,
                req=PreviewCorporateActionRequest(account_id=a1_id),
            )
            assert dup_app.application_status == "SKIPPED_DUPLICATE"

            # Reverse split 1:3 with flag_manual_review -> creates DISCREPANCY_OPEN ReconciliationRecord.
            rev_split_ca = await evt_svc.create_event(
                user_id=owner_id,
                req=CreateCorporateActionRequest(
                    instrument_id=inst_id,
                    action_type=CorporateActionType.REVERSE_SPLIT,
                    ex_date=date(2026, 12, 25),
                    ratio_numerator=Decimal("1"),
                    ratio_denominator=Decimal("3"),
                    cash_in_lieu_policy="flag_manual_review",
                    external_event_key="rev-split-flag",
                    event_status=CorporateActionEventStatus.VERIFIED,
                ),
            )

    # Concurrent FOR SHARE lock held during preview/approve blocks concurrent FOR UPDATE event edit.
    eng2 = db_engine
    ready = asyncio.Event()
    release = asyncio.Event()

    async def holder() -> None:
        async with factory() as c1:
            async with c1.begin():
                svc = CorporateActionApplicationService(c1)
                await svc._lock_event_and_portfolio(
                    user_id=owner_id, portfolio_id=p_id, corporate_action_id=rev_split_ca.id
                )
                ready.set()
                await release.wait()

    task = asyncio.create_task(holder())
    await ready.wait()

    async with factory() as c2:
        async with c2.begin():
            await c2.execute(text("SET LOCAL lock_timeout = '200ms'"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                await CorporateActionEventService(c2).amend_event(
                    user_id=owner_id,
                    corporate_action_id=rev_split_ca.id,
                    req=AmendCorporateActionRequest(notes="blocked"),
                )

    release.set()
    await task

    # Test FAILED -> Retry -> APPLIED + manual_review ReconciliationRecord, plus SYMBOL_CHANGE identifier rotation.
    async with factory() as session:
        async with session.begin():
            app_svc = CorporateActionApplicationService(session)
            prev = await app_svc.preview_application(
                user_id=owner_id,
                portfolio_id=p_id,
                corporate_action_id=rev_split_ca.id,
                req=PreviewCorporateActionRequest(account_id=a1_id),
            )
            await app_svc.approve_application(
                user_id=owner_id,
                portfolio_id=p_id,
                application_id=prev.id,
                req=ApproveCorporateActionRequest(preview_sha256=prev.preview_sha256 or ""),
            )
            failed = await app_svc.mark_application_failed(
                user_id=owner_id,
                portfolio_id=p_id,
                application_id=prev.id,
                error_summary="Simulated transient failure",
            )
            assert failed.application_status == "FAILED"
            assert failed.attempt_count == 1

            retried = await app_svc.apply_application(
                user_id=owner_id,
                portfolio_id=p_id,
                application_id=prev.id,
                req=ApplyCorporateActionRequest(preview_sha256=prev.preview_sha256 or ""),
            )
            assert retried.application_status == "APPLIED"

            recon = (await session.execute(select(ReconciliationRecord))).scalars().all()
            assert len(recon) == 1
            assert recon[0].status == "DISCREPANCY_OPEN"

            # SYMBOL_CHANGE rotates InstrumentIdentifier without creating ledger transactions.
            sym_ca = await CorporateActionEventService(session).create_event(
                user_id=owner_id,
                req=CreateCorporateActionRequest(
                    instrument_id=inst_id,
                    action_type=CorporateActionType.SYMBOL_CHANGE,
                    ex_date=date(2026, 12, 28),
                    external_event_key="infy-rename-2026",
                    event_status=CorporateActionEventStatus.VERIFIED,
                ),
            )
            sym_prev = await app_svc.preview_application(
                user_id=owner_id,
                portfolio_id=p_id,
                corporate_action_id=sym_ca.id,
                req=PreviewCorporateActionRequest(
                    account_id=a1_id,
                    new_identifier_type="nse_symbol",
                    new_identifier_value="INFY_RENAMED",
                ),
            )
            await app_svc.approve_application(
                user_id=owner_id,
                portfolio_id=p_id,
                application_id=sym_prev.id,
                req=ApproveCorporateActionRequest(preview_sha256=sym_prev.preview_sha256 or ""),
            )
            sym_appl = await app_svc.apply_application(
                user_id=owner_id,
                portfolio_id=p_id,
                application_id=sym_prev.id,
                req=ApplyCorporateActionRequest(
                    preview_sha256=sym_prev.preview_sha256 or "",
                    new_identifier_type="nse_symbol",
                    new_identifier_value="INFY_RENAMED",
                ),
            )
            assert sym_appl.generated_transaction_ids == []
            idents = (
                await session.execute(
                    select(InstrumentIdentifier).where(InstrumentIdentifier.instrument_id == inst_id)
                )
            ).scalars().all()
            assert len(idents) == 1
            assert idents[0].id_value == "INFY_RENAMED"
            assert (await verify_audit_chain(session)).valid is True

    _ = DEFAULT_TEST_DB_URL, eng2, PositionSnapshot, ReverseCorporateActionRequest


@pytest.mark.asyncio
async def test_corporate_actions_phase4_revisions_pg(db_engine: AsyncEngine) -> None:
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    app = create_app(make_test_settings())
    from app.db.session import dispose_db, init_db
    init_db(make_test_settings())
    try:
        owner_hdr, _viewer_hdr, inst_inr_id = await _seed_owner_and_viewer(db_engine)
        async with factory() as session:
            async with session.begin():
                eq_cat = (await session.execute(select(AssetCategory).where(AssetCategory.code == "IN_EQUITY"))).scalar_one()
                inst_usd = FinancialInstrument(
                    category_id=eq_cat.id,
                    canonical_symbol="REV_USD",
                    name="Rev Equity USD",
                    exchange_code="NASDAQ",
                    currency="USD",
                    quantity_scale=0,
                    allows_fractional=False,
                    valuation_basis="market_close",
                    allows_short=False,
                )
                inst_tgt = FinancialInstrument(
                    category_id=eq_cat.id,
                    canonical_symbol="REV_TGT",
                    name="Rev Target INR",
                    exchange_code="NSE",
                    currency="INR",
                    quantity_scale=0,
                    allows_fractional=False,
                    valuation_basis="market_close",
                    allows_short=False,
                )
                session.add_all([inst_usd, inst_tgt])
                await session.flush()
                inst_usd_id, inst_tgt_id = inst_usd.id, inst_tgt.id

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # Create INR portfolio & account.
            p_resp = await client.post(
                f"{_PREFIX}/portfolios",
                json={"name": "Rev Portfolio", "base_currency": "INR", "is_default": True},
                headers=owner_hdr,
            )
            assert p_resp.status_code == 201
            p_id = UUID(p_resp.json()["data"]["id"])

            a_resp = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/accounts",
                json={"account_type": "demat_equity", "institution_name": "Groww", "label": "Rev Demat", "base_currency": "INR"},
                headers=owner_hdr,
            )
            assert a_resp.status_code == 201
            a_id = UUID(a_resp.json()["data"]["id"])

            # Seed INR cash + 5 shares of inst_inr + 10 shares of inst_usd.
            dep = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/transactions",
                json={
                    "account_id": str(a_id),
                    "txn_type": "DEPOSIT",
                    "trade_date": "2026-01-01",
                    "settlement_date": "2026-01-01",
                    "settlement_status": "CONFIRMED",
                    "effective_at": "2026-01-01T10:00:00Z",
                    "currency": "INR",
                    "gross_amount": "100000.00",
                    "net_amount": "100000.00",
                    "is_external_cash_flow": True,
                    "source_type": "manual",
                    "idempotency_key": "rev-dep-inr",
                    "legs": [
                        {"entry_account_type": "CASH", "direction": "DEBIT", "amount": "100000.00", "currency": "INR"},
                        {"entry_account_type": "EXTERNAL_CAPITAL", "direction": "CREDIT", "amount": "100000.00", "currency": "INR"},
                    ],
                },
                headers=owner_hdr,
            )
            assert dep.status_code == 201

            buy_inr = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/transactions",
                json={
                    "account_id": str(a_id),
                    "txn_type": "BUY",
                    "trade_date": "2026-01-02",
                    "settlement_date": "2026-01-02",
                    "settlement_status": "CONFIRMED",
                    "effective_at": "2026-01-02T10:00:00Z",
                    "currency": "INR",
                    "gross_amount": "5000.00",
                    "net_amount": "5000.00",
                    "source_type": "manual",
                    "idempotency_key": "rev-buy-inr",
                    "legs": [
                        {
                            "entry_account_type": "ASSET_POSITION",
                            "direction": "DEBIT",
                            "amount": "5000.00",
                            "currency": "INR",
                            "instrument_id": str(inst_inr_id),
                            "quantity": "5",
                            "unit_price": "1000.00",
                        },
                        {"entry_account_type": "CASH", "direction": "CREDIT", "amount": "5000.00", "currency": "INR"},
                    ],
                },
                headers=owner_hdr,
            )
            assert buy_inr.status_code == 201

            buy_usd = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/transactions",
                json={
                    "account_id": str(a_id),
                    "txn_type": "BUY",
                    "trade_date": "2026-01-02",
                    "settlement_date": "2026-01-02",
                    "settlement_status": "CONFIRMED",
                    "effective_at": "2026-01-02T10:05:00Z",
                    "currency": "USD",
                    "fx_rate_to_base": "84.00",
                    "gross_amount": "1000.00",
                    "net_amount": "1000.00",
                    "source_type": "manual",
                    "idempotency_key": "rev-buy-usd",
                    "legs": [
                        {
                            "entry_account_type": "ASSET_POSITION",
                            "direction": "DEBIT",
                            "amount": "1000.00",
                            "currency": "USD",
                            "fx_rate_to_base": "84.00",
                            "instrument_id": str(inst_usd_id),
                            "quantity": "10",
                            "unit_price": "100.00",
                        },
                        {
                            "entry_account_type": "CASH",
                            "direction": "CREDIT",
                            "amount": "1000.00",
                            "currency": "USD",
                            "fx_rate_to_base": "84.00",
                        },
                    ],
                },
                headers=owner_hdr,
            )
            assert buy_usd.status_code == 201

            # 1. Preview input tampering (tax_withheld changed at apply -> 409).
            # 4. Cross-currency dividend without FX rate -> apply fails & persists FAILED; after FX added, retry succeeds.
            div_usd_ca = await client.post(
                f"{_PREFIX}/corporate-actions",
                json={
                    "instrument_id": str(inst_usd_id),
                    "action_type": "DIVIDEND",
                    "ex_date": "2026-02-01",
                    "pay_date": "2026-02-10",
                    "cash_per_unit": "2.00",
                    "currency": "USD",
                    "external_event_key": "rev-usd-div-2026",
                    "event_status": "verified",
                },
                headers=owner_hdr,
            )
            assert div_usd_ca.status_code == 201, div_usd_ca.json()
            div_usd_ca_id = UUID(div_usd_ca.json()["data"]["id"])

            # Finding 3: Preview rejects missing FX rate for cross-currency dividend (422).
            prev_no_fx = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/{div_usd_ca_id}/preview",
                json={"account_id": str(a_id), "tax_withheld": "5.00"},
                headers=owner_hdr,
            )
            assert prev_no_fx.status_code == 422

            # Insert CurrencyExchangeRate USD->INR = 84.00, then preview & approve.
            async with factory() as s_fx:
                async with s_fx.begin():
                    from datetime import datetime, timezone
                    prov_id = (await s_fx.execute(text("SELECT id FROM data_providers LIMIT 1"))).scalar_one_or_none()
                    if prov_id is None:
                        prov_id = uuid4()
                        await s_fx.execute(
                            text(
                                "INSERT INTO data_providers (id, code, name, provider_type, is_active) "
                                "VALUES (:id, 'rbi_ref_test', 'RBI Reference Test', 'fx_rates', true)"
                            ),
                            {"id": prov_id},
                        )
                    now_utc = datetime.now(timezone.utc)
                    s_fx.add(
                        CurrencyExchangeRate(
                            base_currency="USD",
                            quote_currency="INR",
                            rate_date=date(2026, 2, 10),
                            rate=Decimal("84.0000000000"),
                            rate_timestamp=now_utc,
                            rate_type="REFERENCE_EOD",
                            provider_id=prov_id,
                            is_latest=True,
                            fetched_at=now_utc,
                        )
                    )

            prev_div = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/{div_usd_ca_id}/preview",
                json={"account_id": str(a_id), "tax_withheld": "5.00"},
                headers=owner_hdr,
            )
            assert prev_div.status_code == 200
            div_app_id = UUID(prev_div.json()["data"]["id"])
            div_sha = prev_div.json()["data"]["preview_sha256"]

            appr_div = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{div_app_id}/approve",
                json={"preview_sha256": div_sha},
                headers=owner_hdr,
            )
            assert appr_div.status_code == 200

            # Finding 2 & 4: Tampered tax_withheld -> 409 STALE_CORPORATE_ACTION_PREVIEW and does NOT mark FAILED.
            tamper_resp = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{div_app_id}/apply",
                json={"preview_sha256": div_sha, "tax_withheld": "1.00"},
                headers=owner_hdr,
            )
            assert tamper_resp.status_code == 409
            still_approved = await client.get(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{div_app_id}",
                headers=owner_hdr,
            )
            assert still_approved.status_code == 200
            assert still_approved.json()["data"]["application_status"] == "APPROVED"

            # Finding 4: Delete FX rate after approval -> apply hits MissingPriceError (422) and persists FAILED.
            async with factory() as s_del_fx:
                async with s_del_fx.begin():
                    await s_del_fx.execute(
                        text("DELETE FROM currency_exchange_rates WHERE base_currency='USD' AND quote_currency='INR'")
                    )
            fail_resp = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{div_app_id}/apply",
                json={"preview_sha256": div_sha},
                headers=owner_hdr,
            )
            assert fail_resp.status_code == 422
            get_failed = await client.get(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{div_app_id}",
                headers=owner_hdr,
            )
            assert get_failed.status_code == 200
            assert get_failed.json()["data"]["application_status"] == "FAILED"
            assert get_failed.json()["data"]["attempt_count"] == 1
            assert "Missing verified FX rate" in (get_failed.json()["data"]["last_error_summary"] or "")

            # Restore FX rate and /retry WITHOUT repeating tax_withheld (Finding 2: replays approved tax_withheld=5.00).
            async with factory() as s_fx2:
                async with s_fx2.begin():
                    from datetime import datetime, timezone
                    prov_id = (await s_fx2.execute(text("SELECT id FROM data_providers LIMIT 1"))).scalar_one()
                    now_utc = datetime.now(timezone.utc)
                    s_fx2.add(
                        CurrencyExchangeRate(
                            base_currency="USD",
                            quote_currency="INR",
                            rate_date=date(2026, 2, 10),
                            rate=Decimal("84.0000000000"),
                            rate_timestamp=now_utc,
                            rate_type="REFERENCE_EOD",
                            provider_id=prov_id,
                            is_latest=True,
                            fetched_at=now_utc,
                        )
                    )
            retry_resp = await client.post(
                f"{_PREFIX}/portfolios/{p_id}/corporate-actions/applications/{div_app_id}/retry",
                json={"preview_sha256": div_sha},
                headers=owner_hdr,
            )
            assert retry_resp.status_code == 200, retry_resp.json()
            assert retry_resp.json()["data"]["application_status"] == "APPLIED"

            async with factory() as s_chk:
                div_rec = (
                    await s_chk.execute(
                        select(DividendRecord).where(DividendRecord.corporate_action_id == div_usd_ca_id)
                    )
                ).scalar_one()
                assert div_rec.fx_rate_to_base == Decimal("84.0000000000")
                assert div_rec.net_amount == Decimal("15.000000")
                assert div_rec.net_amount_base == Decimal("1260.000000")

        # 2, 3, 5, 6, 7: Service-level checks inside PostgreSQL session.
        async with factory() as session:
            async with session.begin():
                from app.db.models.accounting import Portfolio
                owner_id = (
                    await session.execute(select(Portfolio.user_id).where(Portfolio.id == p_id))
                ).scalar_one()
                ev_svc = CorporateActionEventService(session)
                app_svc = CorporateActionApplicationService(session)

                # 2. SYMBOL_CHANGE without new_identifier_value rejected at preview.
                sym_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_inr_id,
                        action_type=CorporateActionType.SYMBOL_CHANGE,
                        ex_date=date(2026, 3, 1),
                        external_event_key="rev-sym-no-val",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                with pytest.raises(InvalidFinancialValueError):
                    await app_svc.preview_application(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        corporate_action_id=sym_ca.id,
                        req=PreviewCorporateActionRequest(account_id=a_id),
                    )

                # 3. amend_event with invalid ratio rejected (isolated session rolls back on error).
                bad_amend_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_inr_id,
                        action_type=CorporateActionType.SPLIT,
                        ex_date=date(2026, 3, 2),
                        ratio_numerator=Decimal("2"),
                        ratio_denominator=Decimal("1"),
                        external_event_key="rev-split-amend-check",
                        event_status=CorporateActionEventStatus.ANNOUNCED,
                    ),
                )
        async with factory() as s_bad:
            with pytest.raises(InvalidFinancialValueError):
                async with s_bad.begin():
                    await CorporateActionEventService(s_bad).amend_event(
                        user_id=owner_id,
                        corporate_action_id=bad_amend_ca.id,
                        req=AmendCorporateActionRequest(ratio_numerator=Decimal("0")),
                    )
        async with factory() as session:
            async with session.begin():
                ev_svc = CorporateActionEventService(session)
                app_svc = CorporateActionApplicationService(session)

                # 5. Linked cash_in_lieu SELL (UNCONFIRMED) for reverse split 5 -> 2.5 (2 whole + 0.5 residual @ 1200 = 600).
                cil_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_inr_id,
                        action_type=CorporateActionType.REVERSE_SPLIT,
                        ex_date=date(2026, 3, 10),
                        ratio_numerator=Decimal("1"),
                        ratio_denominator=Decimal("2"),
                        cash_per_unit=Decimal("1200"),
                        cash_in_lieu_policy="book_cash",
                        external_event_key="rev-cil-split-2026",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                cil_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=cil_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id),
                )
                await app_svc.approve_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=cil_prev.id,
                    req=ApproveCorporateActionRequest(preview_sha256=cil_prev.preview_sha256 or ""),
                )
                cil_appl = await app_svc.apply_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=cil_prev.id,
                    req=ApplyCorporateActionRequest(preview_sha256=cil_prev.preview_sha256 or ""),
                )
                assert len(cil_appl.generated_transaction_ids) == 2

                snap = (
                    await session.execute(
                        select(PositionSnapshot)
                        .where(
                            PositionSnapshot.portfolio_id == p_id,
                            PositionSnapshot.account_id == a_id,
                            PositionSnapshot.instrument_id == inst_inr_id,
                        )
                        .order_by(PositionSnapshot.as_of_date.desc())
                    )
                ).scalars().first()
                assert snap is not None
                assert snap.quantity == Decimal("2.000000000000")
                assert snap.cost_basis_base == Decimal("4000.000000")

                cash_inr = (
                    await session.execute(
                        select(CashBalance).where(
                            CashBalance.portfolio_id == p_id,
                            CashBalance.account_id == a_id,
                            CashBalance.currency == "INR",
                        )
                    )
                ).scalar_one()
                assert cash_inr.unconfirmed_receivable == Decimal("600.000000")
                assert cash_inr.settled_balance == Decimal("95000.000000")

                # 7. MERGER with cash boot creates CASH DEBIT (UNCONFIRMED) + ReconciliationRecord.
                mrg_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_inr_id,
                        target_instrument_id=inst_tgt_id,
                        action_type=CorporateActionType.MERGER,
                        ex_date=date(2026, 4, 1),
                        ratio_numerator=Decimal("2"),
                        ratio_denominator=Decimal("1"),
                        cash_per_unit=Decimal("50"),
                        currency="INR",
                        external_event_key="rev-merger-boot-2026",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                mrg_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=mrg_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id),
                )
                await app_svc.approve_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=mrg_prev.id,
                    req=ApproveCorporateActionRequest(preview_sha256=mrg_prev.preview_sha256 or ""),
                )
                mrg_appl = await app_svc.apply_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=mrg_prev.id,
                    req=ApplyCorporateActionRequest(preview_sha256=mrg_prev.preview_sha256 or ""),
                )
                assert len(mrg_appl.generated_transaction_ids) == 1
                mrg_recons = (
                    await session.execute(
                        select(ReconciliationRecord).where(
                            ReconciliationRecord.portfolio_id == p_id,
                            ReconciliationRecord.reconciliation_scope == "COST_BASIS",
                            ReconciliationRecord.status == "DISCREPANCY_OPEN",
                        )
                    )
                ).scalars().all()
                assert len(mrg_recons) == 1
                # Finding 1: Target position cost basis is 4000 - 100 (boot) = 3900.000000.
                tgt_snap = (
                    await session.execute(
                        select(PositionSnapshot)
                        .where(
                            PositionSnapshot.portfolio_id == p_id,
                            PositionSnapshot.account_id == a_id,
                            PositionSnapshot.instrument_id == inst_tgt_id,
                        )
                        .order_by(PositionSnapshot.as_of_date.desc())
                    )
                ).scalars().first()
                assert tgt_snap is not None
                assert tgt_snap.quantity == Decimal("4.000000000000")
                assert tgt_snap.cost_basis_base == Decimal("3900.000000")

                # Finding 6: Refreshing an existing PortfolioValuation clears stale cash_value when FX is missing or converts when present.
                from datetime import datetime, timezone

                from app.db.models.accounting import PortfolioValuation
                pv = PortfolioValuation(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    valuation_date=date(2026, 4, 1),
                    base_currency="INR",
                    total_market_value=Decimal("100000.00"),
                    valued_market_value=Decimal("100000.00"),
                    cash_value=Decimal("99999.00"),
                    total_invested_net=Decimal("100000.00"),
                    total_cost_basis=Decimal("10000.00"),
                    unrealized_pnl=Decimal("0.00"),
                    completeness_status="COMPLETE",
                    missing_price_count=0,
                    stale_price_count=0,
                    missing_fx_count=0,
                    computed_at=datetime.now(timezone.utc),
                )
                session.add(pv)
                await session.flush()
                # Portfolio has INR and USD cash, and USD/INR FX rate is on 2026-02-10 -> converts!
                await app_svc._refresh_existing_valuation(
                    user_id=owner_id, portfolio_id=p_id, valuation_date=date(2026, 4, 1)
                )
                assert pv.completeness_status == "INCOMPLETE"
                assert pv.valued_market_value == Decimal("0.000000")
                assert pv.xirr is None
                assert pv.cash_value != Decimal("99999.000000")
                # If USD/INR FX is absent on 2026-01-15, stale cash_value is cleared to 0 and marked INCOMPLETE.
                pv_stale = PortfolioValuation(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    valuation_date=date(2026, 1, 15),
                    base_currency="INR",
                    total_market_value=Decimal("50000.00"),
                    valued_market_value=Decimal("50000.00"),
                    cash_value=Decimal("88888.00"),
                    total_invested_net=Decimal("100000.00"),
                    total_cost_basis=Decimal("10000.00"),
                    unrealized_pnl=Decimal("0.00"),
                    completeness_status="COMPLETE",
                    missing_price_count=0,
                    stale_price_count=0,
                    missing_fx_count=0,
                    computed_at=datetime.now(timezone.utc),
                )
                session.add(pv_stale)
                await session.flush()
                await app_svc._refresh_existing_valuation(
                    user_id=owner_id, portfolio_id=p_id, valuation_date=date(2026, 1, 15)
                )
                assert pv_stale.completeness_status == "INCOMPLETE"
                assert pv_stale.cash_value == Decimal("0.000000")

                # 6. Tolerance duplicate detection on external dividend (exact vs ambiguous).
                # External dividend of 20.00 INR on 2026-04-10 for inst_tgt_id (4 shares).
                # CA with cash_per_unit=5.00 -> 20.00 -> MATCHED_EXTERNAL_TXN (SKIPPED_DUPLICATE).
                # CA with cash_per_unit=10.00 -> 40.00 -> AMBIGUOUS_REVIEW (PREVIEWED).
                from datetime import datetime, timezone

                from app.accounting.services.commands import JournalLegInput, PostTransactionCommand
                from app.accounting.services.posting_service import PostingService
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        account_id=a_id,
                        txn_type="DIVIDEND",
                        trade_date=date(2026, 4, 10),
                        settlement_date=date(2026, 4, 10),
                        settlement_status="CONFIRMED",
                        effective_at=datetime(2026, 4, 10, 12, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("20.00"),
                        net_amount=Decimal("20.00"),
                        source_type="manual",
                        idempotency_key="ext-div-tgt-2026",
                        legs=(
                            JournalLegInput("CASH", "DEBIT", Decimal("20.00"), "INR"),
                            JournalLegInput(
                                "INCOME_DIVIDEND", "CREDIT", Decimal("20.00"), "INR",
                                instrument_id=inst_tgt_id,
                            ),
                        ),
                    )
                )
                dup_exact_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_tgt_id,
                        action_type=CorporateActionType.DIVIDEND,
                        ex_date=date(2026, 4, 10),
                        pay_date=date(2026, 4, 10),
                        cash_per_unit=Decimal("5.00"),
                        currency="INR",
                        external_event_key="rev-dup-exact",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                dup_exact_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=dup_exact_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id),
                )
                assert dup_exact_prev.duplicate_check_status == "MATCHED_EXTERNAL_TXN"
                assert dup_exact_prev.application_status == "SKIPPED_DUPLICATE"

                dup_ambig_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_tgt_id,
                        action_type=CorporateActionType.DIVIDEND,
                        ex_date=date(2026, 4, 10),
                        pay_date=date(2026, 4, 10),
                        cash_per_unit=Decimal("10.00"),
                        currency="INR",
                        external_event_key="rev-dup-ambig",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                dup_ambig_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=dup_ambig_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id),
                )
                assert dup_ambig_prev.duplicate_check_status == "AMBIGUOUS_REVIEW"
                assert dup_ambig_prev.application_status == "PREVIEWED"

                # Rev 2 Finding 1: Zero-cost merger position with cash boot posts cleanly with 0 target cost (no artificial 0.000001).
                inst_zero = FinancialInstrument(
                    category_id=eq_cat.id,
                    canonical_symbol="REV_ZERO",
                    name="Rev Zero Cost",
                    exchange_code="NSE",
                    currency="INR",
                    quantity_scale=0,
                    allows_fractional=False,
                    valuation_basis="market_close",
                    allows_short=False,
                )
                session.add(inst_zero)
                await session.flush()
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        account_id=a_id,
                        txn_type="TRANSFER_IN",
                        trade_date=date(2026, 4, 15),
                        settlement_date=date(2026, 4, 15),
                        settlement_status="CONFIRMED",
                        effective_at=datetime(2026, 4, 15, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("0.00"),
                        net_amount=Decimal("0.00"),
                        is_external_cash_flow=True,
                        source_type="manual",
                        idempotency_key="rev-zero-cost-transfer",
                        legs=(
                            JournalLegInput(
                                "ASSET_POSITION", "DEBIT", Decimal("0.00"), "INR",
                                instrument_id=inst_zero.id, quantity=Decimal("10"),
                            ),
                            JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("0.00"), "INR"),
                        ),
                    )
                )
                zero_mrg_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_zero.id,
                        target_instrument_id=inst_tgt_id,
                        action_type=CorporateActionType.MERGER,
                        ex_date=date(2026, 4, 20),
                        ratio_numerator=Decimal("1"),
                        ratio_denominator=Decimal("1"),
                        cash_per_unit=Decimal("15"),
                        currency="INR",
                        external_event_key="rev-zero-cost-merger",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                zm_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=zero_mrg_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id),
                )
                await app_svc.approve_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=zm_prev.id,
                    req=ApproveCorporateActionRequest(preview_sha256=zm_prev.preview_sha256 or ""),
                )
                zm_appl = await app_svc.apply_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=zm_prev.id,
                    req=ApplyCorporateActionRequest(preview_sha256=zm_prev.preview_sha256 or ""),
                )
                assert len(zm_appl.generated_transaction_ids) == 1

                # Rev 2 Finding 2 & Rev 3 & Rev 4: Cross-currency dividend reinvestment converts INR dividend -> USD -> units
                # AND capitalizes ONLY reinvested_units * NAV (1 * $100 = $100), retaining unused $19.047619 (INR 1,600) in cash.
                cash_inr_before = (
                    await session.execute(
                        select(CashBalance.settled_balance).where(
                            CashBalance.portfolio_id == p_id,
                            CashBalance.account_id == a_id,
                            CashBalance.currency == "INR",
                        )
                    )
                ).scalar_one()
                cash_usd_before = (
                    await session.execute(
                        select(CashBalance.settled_balance).where(
                            CashBalance.portfolio_id == p_id,
                            CashBalance.account_id == a_id,
                            CashBalance.currency == "USD",
                        )
                    )
                ).scalar_one()
                reinv_ca_ok = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_usd_id,
                        action_type=CorporateActionType.DIVIDEND_REINVEST,
                        ex_date=date(2026, 4, 24),
                        pay_date=date(2026, 4, 24),
                        cash_per_unit=Decimal("1000"),
                        currency="INR",
                        external_event_key="rev-reinv-ccy-ok",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                reinv_ok_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=reinv_ca_ok.id,
                    req=PreviewCorporateActionRequest(account_id=a_id, reinvestment_price=Decimal("100")),
                )
                await app_svc.approve_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=reinv_ok_prev.id,
                    req=ApproveCorporateActionRequest(preview_sha256=reinv_ok_prev.preview_sha256 or ""),
                )
                reinv_ok_appl = await app_svc.apply_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=reinv_ok_prev.id,
                    req=ApplyCorporateActionRequest(preview_sha256=reinv_ok_prev.preview_sha256 or ""),
                )
                assert len(reinv_ok_appl.generated_transaction_ids) == 2
                from app.db.models.accounting import Transaction, TransactionEntry
                reinv_txn = (
                    await session.execute(
                        select(Transaction).where(Transaction.id == reinv_ok_appl.generated_transaction_ids[1])
                    )
                ).scalar_one()
                assert reinv_txn.txn_type == "REINVESTMENT"
                assert reinv_txn.currency == "USD"
                assert reinv_txn.fx_rate_to_base == Decimal("84.0000000000")
                assert reinv_txn.net_amount == Decimal("100.000000")
                reinv_entries = (
                    await session.execute(
                        select(TransactionEntry).where(TransactionEntry.transaction_id == reinv_txn.id)
                    )
                ).scalars().all()
                asset_leg = next(e for e in reinv_entries if e.entry_account_type == "ASSET_POSITION")
                cash_leg = next(e for e in reinv_entries if e.entry_account_type == "CASH")
                assert asset_leg.quantity == Decimal("1.000000000000")
                assert asset_leg.amount == Decimal("100.000000")
                assert asset_leg.base_amount == Decimal("8400.000000")
                assert cash_leg.currency == "INR"
                assert cash_leg.amount == Decimal("8400.000000")
                assert cash_leg.base_amount == Decimal("8400.000000")

                cash_inr_after = (
                    await session.execute(
                        select(CashBalance.settled_balance).where(
                            CashBalance.portfolio_id == p_id,
                            CashBalance.account_id == a_id,
                            CashBalance.currency == "INR",
                        )
                    )
                ).scalar_one()
                cash_usd_after = (
                    await session.execute(
                        select(CashBalance.settled_balance).where(
                            CashBalance.portfolio_id == p_id,
                            CashBalance.account_id == a_id,
                            CashBalance.currency == "USD",
                        )
                    )
                ).scalar_one()
                assert cash_inr_after - cash_inr_before == Decimal("1600.000000")
                assert cash_usd_after - cash_usd_before == Decimal("0.000000")

                reinv_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_usd_id,
                        action_type=CorporateActionType.DIVIDEND_REINVEST,
                        ex_date=date(2026, 4, 25),
                        pay_date=date(2026, 4, 25),
                        cash_per_unit=Decimal("10"),
                        currency="INR",
                        external_event_key="rev-reinv-fx-hash",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                reinv_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=reinv_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id, reinvestment_price=Decimal("100")),
                )
                await app_svc.approve_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=reinv_prev.id,
                    req=ApproveCorporateActionRequest(preview_sha256=reinv_prev.preview_sha256 or ""),
                )
                # Mutate USD/INR FX rate after approval -> apply MUST reject with StaleCorporateActionPreviewError.
                prov_id = (await session.execute(text("SELECT id FROM data_providers LIMIT 1"))).scalar_one()
                now_utc = datetime.now(timezone.utc)
                session.add(
                    CurrencyExchangeRate(
                        base_currency="USD",
                        quote_currency="INR",
                        rate_date=date(2026, 4, 25),
                        rate=Decimal("86.0000000000"),
                        rate_timestamp=now_utc,
                        rate_type="REFERENCE_EOD",
                        provider_id=prov_id,
                        is_latest=True,
                        fetched_at=now_utc,
                    )
                )
                await session.flush()
                with pytest.raises(StaleCorporateActionPreviewError):
                    await app_svc.apply_application(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        application_id=reinv_prev.id,
                        req=ApplyCorporateActionRequest(preview_sha256=reinv_prev.preview_sha256 or ""),
                    )

                # Bugs #3, #4, #5, #7, #8, #9:
                # 1) Bonus fractional CIL on inst_inr_id (2:1? No, 1:4 on 2 shares -> 0.5 residual) preserves 100% original cost basis!
                # First buy 3 shares of inst_zero2 (INR, 1000/share = 3000 cost) -> 1:2 bonus = 1.5 bonus -> 1 whole + 0.5 CIL @ 1200 = 600.
                # Retained position: 4 shares, cost basis MUST remain 3000.000000 (0 cost consumed by bonus CIL).
                inst_b = FinancialInstrument(
                    category_id=eq_cat.id,
                    canonical_symbol="REV_BONUS_CIL",
                    name="Rev Bonus CIL",
                    exchange_code="NSE",
                    currency="INR",
                    quantity_scale=0,
                    allows_fractional=False,
                    valuation_basis="market_close",
                    allows_short=False,
                )
                session.add(inst_b)
                await session.flush()
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        account_id=a_id,
                        txn_type="BUY",
                        trade_date=date(2026, 4, 26),
                        settlement_date=date(2026, 4, 26),
                        settlement_status="CONFIRMED",
                        effective_at=datetime(2026, 4, 26, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("3000.00"),
                        net_amount=Decimal("3000.00"),
                        source_type="manual",
                        idempotency_key="rev-buy-bonus-cil",
                        legs=(
                            JournalLegInput(
                                "ASSET_POSITION", "DEBIT", Decimal("3000.00"), "INR",
                                instrument_id=inst_b.id, quantity=Decimal("3"), unit_price=Decimal("1000.00"),
                            ),
                            JournalLegInput("CASH", "CREDIT", Decimal("3000.00"), "INR"),
                        ),
                    )
                )
                bonus_cil_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_b.id,
                        action_type=CorporateActionType.BONUS,
                        ex_date=date(2026, 4, 28),
                        ratio_numerator=Decimal("1"),
                        ratio_denominator=Decimal("2"),
                        cash_per_unit=Decimal("1200"),
                        currency="INR",
                        cash_in_lieu_policy="book_cash",
                        external_event_key="rev-bonus-cil-2026",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                bc_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=bonus_cil_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id),
                )
                await app_svc.approve_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=bc_prev.id,
                    req=ApproveCorporateActionRequest(preview_sha256=bc_prev.preview_sha256 or ""),
                )
                bc_appl = await app_svc.apply_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=bc_prev.id,
                    req=ApplyCorporateActionRequest(preview_sha256=bc_prev.preview_sha256 or ""),
                )
                assert len(bc_appl.generated_transaction_ids) == 2
                bc_snap = (
                    await session.execute(
                        select(PositionSnapshot)
                        .where(
                            PositionSnapshot.portfolio_id == p_id,
                            PositionSnapshot.account_id == a_id,
                            PositionSnapshot.instrument_id == inst_b.id,
                        )
                        .order_by(PositionSnapshot.as_of_date.desc())
                    )
                ).scalars().first()
                assert bc_snap is not None
                assert bc_snap.quantity == Decimal("4.000000000000")
                assert bc_snap.cost_basis_base == Decimal("3000.000000")

                # Bug #9: Reversing bonus_cil_ca refreshes existing PortfolioValuation for 2026-04-28.
                pv_rev = PortfolioValuation(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    valuation_date=date(2026, 4, 28),
                    base_currency="INR",
                    total_market_value=Decimal("100000.00"),
                    valued_market_value=Decimal("100000.00"),
                    cash_value=Decimal("77777.00"),
                    total_invested_net=Decimal("100000.00"),
                    total_cost_basis=Decimal("10000.00"),
                    unrealized_pnl=Decimal("0.00"),
                    completeness_status="COMPLETE",
                    missing_price_count=0,
                    stale_price_count=0,
                    missing_fx_count=0,
                    computed_at=datetime.now(timezone.utc),
                )
                session.add(pv_rev)
                await session.flush()
                await app_svc.reverse_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=bc_appl.id,
                    req=ReverseCorporateActionRequest(notes="Rev5 valuation refresh check"),
                )
                assert pv_rev.total_market_value is None
                assert pv_rev.cash_value != Decimal("77777.000000")

                # Bug #3 & #4: Cross-currency MERGER (inst_usd -> inst_tgt INR) records native USD cost on credit leg & INR on debit leg.
                ccy_mrg_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_usd_id,
                        target_instrument_id=inst_tgt_id,
                        action_type=CorporateActionType.MERGER,
                        ex_date=date(2026, 4, 29),
                        ratio_numerator=Decimal("1"),
                        ratio_denominator=Decimal("1"),
                        external_event_key="rev-ccy-merger-usd-inr",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                cm_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=ccy_mrg_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id),
                )
                await app_svc.approve_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=cm_prev.id,
                    req=ApproveCorporateActionRequest(preview_sha256=cm_prev.preview_sha256 or ""),
                )
                cm_appl = await app_svc.apply_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=cm_prev.id,
                    req=ApplyCorporateActionRequest(preview_sha256=cm_prev.preview_sha256 or ""),
                )
                assert len(cm_appl.generated_transaction_ids) == 1
                cm_entries = (
                    await session.execute(
                        select(TransactionEntry).where(
                            TransactionEntry.transaction_id == cm_appl.generated_transaction_ids[0]
                        )
                    )
                ).scalars().all()
                usd_credit = next(
                    e for e in cm_entries
                    if e.entry_account_type == "ASSET_POSITION" and e.direction == "CREDIT"
                )
                assert usd_credit.currency == "USD"
                assert usd_credit.amount == Decimal("1100.000000")
                assert usd_credit.base_amount == Decimal("92400.000000")

                # Rev 6 Finding 1 & Verification Area 3: Merger with cash boot + fractional CIL + 0 whole target shares.
                inst_frac_src = FinancialInstrument(
                    category_id=eq_cat.id,
                    canonical_symbol="REV_MRG_FRAC",
                    name="Rev Merger Frac",
                    exchange_code="NSE",
                    currency="INR",
                    quantity_scale=0,
                    allows_fractional=False,
                    valuation_basis="market_close",
                    allows_short=False,
                )
                session.add(inst_frac_src)
                await session.flush()
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        account_id=a_id,
                        txn_type="BUY",
                        trade_date=date(2026, 5, 1),
                        settlement_date=date(2026, 5, 1),
                        settlement_status="CONFIRMED",
                        effective_at=datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("1000.00"),
                        net_amount=Decimal("1000.00"),
                        source_type="manual",
                        idempotency_key="rev6-buy-mrg-frac",
                        legs=(
                            JournalLegInput(
                                "ASSET_POSITION", "DEBIT", Decimal("1000.00"), "INR",
                                instrument_id=inst_frac_src.id, quantity=Decimal("1"), unit_price=Decimal("1000.00"),
                            ),
                            JournalLegInput("CASH", "CREDIT", Decimal("1000.00"), "INR"),
                        ),
                    )
                )
                mrg_cil_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_frac_src.id,
                        target_instrument_id=inst_tgt_id,
                        action_type=CorporateActionType.MERGER,
                        ex_date=date(2026, 5, 5),
                        ratio_numerator=Decimal("1"),
                        ratio_denominator=Decimal("2"),
                        cash_per_unit=Decimal("50"),
                        issue_price_per_unit=Decimal("200"),
                        currency="INR",
                        cash_in_lieu_policy="book_cash",
                        external_event_key="rev6-mrg-boot-cil-0whole",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                mc_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=mrg_cil_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id),
                )
                assert mc_prev.cash_in_lieu_expected == "100.000000"
                await app_svc.approve_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=mc_prev.id,
                    req=ApproveCorporateActionRequest(preview_sha256=mc_prev.preview_sha256 or ""),
                )
                mc_appl = await app_svc.apply_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=mc_prev.id,
                    req=ApplyCorporateActionRequest(preview_sha256=mc_prev.preview_sha256 or ""),
                )
                assert len(mc_appl.generated_transaction_ids) == 2

                # Rev 6 Verification Area 1: Cross-currency RIGHTS_ISSUE (INR cash subscribing USD shares).
                inst_rights_usd = FinancialInstrument(
                    category_id=eq_cat.id,
                    canonical_symbol="REV6_RIGHTS_USD",
                    name="Rev6 Rights USD",
                    exchange_code="NASDAQ",
                    currency="USD",
                    quantity_scale=0,
                    allows_fractional=False,
                    valuation_basis="market_close",
                    allows_short=False,
                )
                session.add(inst_rights_usd)
                await session.flush()
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        account_id=a_id,
                        txn_type="BUY",
                        trade_date=date(2026, 5, 1),
                        settlement_date=date(2026, 5, 1),
                        settlement_status="CONFIRMED",
                        effective_at=datetime(2026, 5, 1, 10, 5, tzinfo=timezone.utc),
                        currency="USD",
                        fx_rate_to_base=Decimal("84.00"),
                        gross_amount=Decimal("400.00"),
                        net_amount=Decimal("400.00"),
                        source_type="manual",
                        idempotency_key="rev6-buy-rights-usd",
                        legs=(
                            JournalLegInput(
                                "ASSET_POSITION", "DEBIT", Decimal("400.00"), "USD",
                                fx_rate_to_base=Decimal("84.00"),
                                instrument_id=inst_rights_usd.id, quantity=Decimal("4"), unit_price=Decimal("100.00"),
                            ),
                            JournalLegInput(
                                "CASH", "CREDIT", Decimal("400.00"), "USD",
                                fx_rate_to_base=Decimal("84.00"),
                            ),
                        ),
                    )
                )
                rights_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_rights_usd.id,
                        action_type=CorporateActionType.RIGHTS_ISSUE,
                        ex_date=date(2026, 5, 10),
                        ratio_numerator=Decimal("1"),
                        ratio_denominator=Decimal("2"),
                        issue_price_per_unit=Decimal("4200"),
                        currency="INR",
                        external_event_key="rev6-rights-inr-for-usd",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                r_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=rights_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id, subscribed_quantity=Decimal("2")),
                )
                await app_svc.approve_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=r_prev.id,
                    req=ApproveCorporateActionRequest(preview_sha256=r_prev.preview_sha256 or ""),
                )
                r_appl = await app_svc.apply_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=r_prev.id,
                    req=ApplyCorporateActionRequest(preview_sha256=r_prev.preview_sha256 or ""),
                )
                assert len(r_appl.generated_transaction_ids) == 1
                from app.db.models.accounting import TransactionEntry
                r_asset_entry = (
                    await session.execute(
                        select(TransactionEntry).where(
                            TransactionEntry.transaction_id == r_appl.generated_transaction_ids[0],
                            TransactionEntry.entry_account_type == "ASSET_POSITION",
                        )
                    )
                ).scalar_one()
                assert r_asset_entry.currency == "USD"
                # 8400 INR / 86 (USD/INR on 2026-05-10) = 97.674419 USD -> 48.8372095000 USD/share.
                assert r_asset_entry.amount == Decimal("97.674419")
                assert r_asset_entry.unit_price == Decimal("48.8372095000")

                # Rev 6 Verification Area 2: Dividend reversal allows superseding/new dividend without stale DividendRecord collision.
                div_rev_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_rights_usd.id,
                        action_type=CorporateActionType.DIVIDEND,
                        ex_date=date(2026, 5, 15),
                        pay_date=date(2026, 5, 15),
                        cash_per_unit=Decimal("10"),
                        currency="INR",
                        external_event_key="rev6-div-rev-reapply",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                dr_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=div_rev_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id),
                )
                await app_svc.approve_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=dr_prev.id,
                    req=ApproveCorporateActionRequest(preview_sha256=dr_prev.preview_sha256 or ""),
                )
                dr_appl = await app_svc.apply_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=dr_prev.id,
                    req=ApplyCorporateActionRequest(preview_sha256=dr_prev.preview_sha256 or ""),
                )
                await app_svc.reverse_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=dr_appl.id,
                    req=ReverseCorporateActionRequest(notes="Rev6 dividend reversal test"),
                )
                dr_prev2 = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=div_rev_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id),
                )
                await app_svc.approve_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=dr_prev2.id,
                    req=ApproveCorporateActionRequest(preview_sha256=dr_prev2.preview_sha256 or ""),
                )
                dr_appl2 = await app_svc.apply_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=dr_prev2.id,
                    req=ApplyCorporateActionRequest(preview_sha256=dr_prev2.preview_sha256 or ""),
                )
                assert dr_appl2.application_status == "APPLIED"

                # Rev 7 Bug 1: Cross-currency MERGER cash-boot cost allocation converts boot to base currency.
                inst_xc_mrg = FinancialInstrument(
                    category_id=eq_cat.id,
                    canonical_symbol="REV7_XC_MRG",
                    name="Rev7 Cross-Ccy Merger Src",
                    exchange_code="NSE",
                    currency="INR",
                    quantity_scale=0,
                    allows_fractional=False,
                    valuation_basis="market_close",
                    allows_short=False,
                )
                session.add(inst_xc_mrg)
                await session.flush()
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        account_id=a_id,
                        txn_type="BUY",
                        trade_date=date(2026, 5, 16),
                        settlement_date=date(2026, 5, 16),
                        settlement_status="CONFIRMED",
                        effective_at=datetime(2026, 5, 16, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("10000.00"),
                        net_amount=Decimal("10000.00"),
                        source_type="manual",
                        idempotency_key="rev7-buy-xc-mrg",
                        legs=(
                            JournalLegInput(
                                "ASSET_POSITION", "DEBIT", Decimal("10000.00"), "INR",
                                instrument_id=inst_xc_mrg.id, quantity=Decimal("1"), unit_price=Decimal("10000.00"),
                            ),
                            JournalLegInput("CASH", "CREDIT", Decimal("10000.00"), "INR"),
                        ),
                    )
                )
                xc_mrg_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_xc_mrg.id,
                        target_instrument_id=inst_usd_id,
                        action_type=CorporateActionType.MERGER,
                        ex_date=date(2026, 5, 20),
                        ratio_numerator=Decimal("1"),
                        ratio_denominator=Decimal("1"),
                        cash_per_unit=Decimal("50"),
                        currency="USD",
                        external_event_key="rev7-xc-mrg-boot",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                xc_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=xc_mrg_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id),
                )
                await app_svc.approve_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=xc_prev.id,
                    req=ApproveCorporateActionRequest(preview_sha256=xc_prev.preview_sha256 or ""),
                )
                xc_appl = await app_svc.apply_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=xc_prev.id,
                    req=ApplyCorporateActionRequest(preview_sha256=xc_prev.preview_sha256 or ""),
                )
                assert len(xc_appl.generated_transaction_ids) == 1
                # 50 USD * 86 (latest USD/INR) = 4300 INR boot -> target cost base = 10000 - 4300 = 5700 INR (66.279070 USD).
                xc_snap = (
                    await session.execute(
                        select(PositionSnapshot)
                        .where(
                            PositionSnapshot.portfolio_id == p_id,
                            PositionSnapshot.account_id == a_id,
                            PositionSnapshot.instrument_id == inst_usd_id,
                        )
                        .order_by(PositionSnapshot.as_of_date.desc())
                    )
                ).scalars().first()
                assert xc_snap is not None
                assert xc_snap.cost_basis_native == Decimal("66.279070")
                assert xc_snap.cost_basis_base == Decimal("5700.000020")

                # Rev 7 Bug 2: Historical valuation refresh uses cash up to valuation_date, not later cash movements.
                hist_val = PortfolioValuation(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    valuation_date=date(2026, 2, 15),
                    base_currency="INR",
                    total_market_value=Decimal("100000.000000"),
                    valued_market_value=Decimal("95000.000000"),
                    cash_value=Decimal("0.000000"),
                    total_invested_net=Decimal("100000.000000"),
                    total_cost_basis=Decimal("0.000000"),
                    unrealized_pnl=Decimal("0.000000"),
                    realized_pnl_cum=Decimal("0.000000"),
                    dividends_cum=Decimal("0.000000"),
                    fees_cum=Decimal("0.000000"),
                    taxes_cum=Decimal("0.000000"),
                    completeness_status="COMPLETE",
                    computed_at=datetime.now(timezone.utc),
                )
                session.add(hist_val)
                await session.flush()
                # Deposit 50,000 INR on 2026-06-01 (well AFTER 2026-01-05).
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        account_id=a_id,
                        txn_type="DEPOSIT",
                        trade_date=date(2026, 6, 1),
                        settlement_date=date(2026, 6, 1),
                        settlement_status="CONFIRMED",
                        effective_at=datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("50000.00"),
                        net_amount=Decimal("50000.00"),
                        is_external_cash_flow=True,
                        source_type="manual",
                        idempotency_key="rev7-later-deposit",
                        legs=(
                            JournalLegInput("CASH", "DEBIT", Decimal("50000.00"), "INR"),
                            JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("50000.00"), "INR"),
                        ),
                    )
                )
                await app_svc._refresh_existing_valuation(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    valuation_date=date(2026, 2, 15),
                )
                await session.flush()
                # As of 2026-02-15: 95,000 INR + (-985 USD * 84 = -82,740 INR) = 12,260 INR.
                # The 50,000 INR deposit on 2026-06-01 MUST NOT be included.
                assert hist_val.cash_value == Decimal("12260.000000")

                # Rev 8 Finding 1 (P1): Ordinary purchase matching rights qty (5) but NOT issue price (1000 vs 400)
                # must NOT be auto-skipped as SKIPPED_DUPLICATE (flags AMBIGUOUS_REVIEW in PREVIEWED).
                inst_rights_dup = FinancialInstrument(
                    category_id=eq_cat.id,
                    canonical_symbol="REV8_RIGHTS_DUP",
                    name="Rev8 Rights Dup Check",
                    exchange_code="NSE",
                    currency="INR",
                    quantity_scale=0,
                    allows_fractional=False,
                    valuation_basis="market_close",
                    allows_short=False,
                )
                session.add(inst_rights_dup)
                await session.flush()
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        account_id=a_id,
                        txn_type="BUY",
                        trade_date=date(2026, 6, 5),
                        settlement_date=date(2026, 6, 5),
                        settlement_status="CONFIRMED",
                        effective_at=datetime(2026, 6, 5, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("10000.00"),
                        net_amount=Decimal("10000.00"),
                        source_type="manual",
                        idempotency_key="rev8-buy-rights-base",
                        legs=(
                            JournalLegInput(
                                "ASSET_POSITION", "DEBIT", Decimal("10000.00"), "INR",
                                instrument_id=inst_rights_dup.id, quantity=Decimal("10"), unit_price=Decimal("1000.00"),
                            ),
                            JournalLegInput("CASH", "CREDIT", Decimal("10000.00"), "INR"),
                        ),
                    )
                )
                # Independent market BUY for 5 shares @ 1000 = 5000 INR on ex_date (rights issue price is 400 -> 2000 INR).
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        account_id=a_id,
                        txn_type="BUY",
                        trade_date=date(2026, 6, 10),
                        settlement_date=date(2026, 6, 10),
                        settlement_status="CONFIRMED",
                        effective_at=datetime(2026, 6, 10, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("5000.00"),
                        net_amount=Decimal("5000.00"),
                        source_type="manual",
                        idempotency_key="rev8-ordinary-buy-5",
                        legs=(
                            JournalLegInput(
                                "ASSET_POSITION", "DEBIT", Decimal("5000.00"), "INR",
                                instrument_id=inst_rights_dup.id, quantity=Decimal("5"), unit_price=Decimal("1000.00"),
                            ),
                            JournalLegInput("CASH", "CREDIT", Decimal("5000.00"), "INR"),
                        ),
                    )
                )
                rights_dup_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_rights_dup.id,
                        action_type=CorporateActionType.RIGHTS_ISSUE,
                        ex_date=date(2026, 6, 10),
                        ratio_numerator=Decimal("1"),
                        ratio_denominator=Decimal("2"),
                        issue_price_per_unit=Decimal("400"),
                        currency="INR",
                        external_event_key="rev8-rights-no-false-skip",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                rd_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=rights_dup_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id, subscribed_quantity=Decimal("5")),
                )
                assert rd_prev.application_status == "PREVIEWED"
                assert rd_prev.duplicate_check_status == "AMBIGUOUS_REVIEW"

                # Rev 8 Finding 2 (P2): Reversed dividend with tax must NOT remain in valuation dividends_cum / taxes_cum.
                div_tax_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_rights_dup.id,
                        action_type=CorporateActionType.DIVIDEND,
                        ex_date=date(2026, 6, 15),
                        pay_date=date(2026, 6, 15),
                        cash_per_unit=Decimal("20"),
                        currency="INR",
                        external_event_key="rev8-div-tax-val-refresh",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                val_div_date = PortfolioValuation(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    valuation_date=date(2026, 6, 15),
                    base_currency="INR",
                    total_market_value=Decimal("100000.000000"),
                    valued_market_value=Decimal("95000.000000"),
                    cash_value=Decimal("0.000000"),
                    total_invested_net=Decimal("100000.000000"),
                    total_cost_basis=Decimal("0.000000"),
                    unrealized_pnl=Decimal("0.000000"),
                    realized_pnl_cum=Decimal("0.000000"),
                    dividends_cum=Decimal("0.000000"),
                    fees_cum=Decimal("0.000000"),
                    taxes_cum=Decimal("0.000000"),
                    completeness_status="COMPLETE",
                    computed_at=datetime.now(timezone.utc),
                )
                session.add(val_div_date)
                await session.flush()

                dt_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=div_tax_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id, tax_withheld=Decimal("30.00")),
                )
                await app_svc.approve_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=dt_prev.id,
                    req=ApproveCorporateActionRequest(preview_sha256=dt_prev.preview_sha256 or ""),
                )
                dt_appl = await app_svc.apply_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=dt_prev.id,
                    req=ApplyCorporateActionRequest(preview_sha256=dt_prev.preview_sha256 or ""),
                )
                await session.refresh(val_div_date)
                div_before_rev = val_div_date.dividends_cum
                tax_before_rev = val_div_date.taxes_cum
                assert tax_before_rev >= Decimal("30.000000")

                await app_svc.reverse_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=dt_appl.id,
                    req=ReverseCorporateActionRequest(notes="Rev8 dividend tax valuation refresh"),
                )
                await session.refresh(val_div_date)
                # Gross dividend on 15 shares @ 20 = 300 INR, tax = 30 INR -> both must be removed after reversal.
                assert val_div_date.dividends_cum == div_before_rev - Decimal("300.000000")
                assert val_div_date.taxes_cum == tax_before_rev - Decimal("30.000000")

                # Rev 8 Additional: Cross-currency fractional CIL on MERGER (INR source -> USD target, INR CIL).
                inst_xc_cil = FinancialInstrument(
                    category_id=eq_cat.id,
                    canonical_symbol="REV8_XC_CIL",
                    name="Rev8 Cross-Ccy CIL Src",
                    exchange_code="NSE",
                    currency="INR",
                    quantity_scale=0,
                    allows_fractional=False,
                    valuation_basis="market_close",
                    allows_short=False,
                )
                session.add(inst_xc_cil)
                await session.flush()
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        account_id=a_id,
                        txn_type="BUY",
                        trade_date=date(2026, 6, 18),
                        settlement_date=date(2026, 6, 18),
                        settlement_status="CONFIRMED",
                        effective_at=datetime(2026, 6, 18, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("2000.00"),
                        net_amount=Decimal("2000.00"),
                        source_type="manual",
                        idempotency_key="rev8-buy-xc-cil",
                        legs=(
                            JournalLegInput(
                                "ASSET_POSITION", "DEBIT", Decimal("2000.00"), "INR",
                                instrument_id=inst_xc_cil.id, quantity=Decimal("1"), unit_price=Decimal("2000.00"),
                            ),
                            JournalLegInput("CASH", "CREDIT", Decimal("2000.00"), "INR"),
                        ),
                    )
                )
                xc_cil_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_xc_cil.id,
                        target_instrument_id=inst_usd_id,
                        action_type=CorporateActionType.MERGER,
                        ex_date=date(2026, 6, 20),
                        ratio_numerator=Decimal("1"),
                        ratio_denominator=Decimal("2"),
                        issue_price_per_unit=Decimal("1500"),
                        currency="INR",
                        cash_in_lieu_policy="book_cash",
                        external_event_key="rev8-xc-mrg-cil",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                xcc_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=xc_cil_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id),
                )
                await app_svc.approve_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=xcc_prev.id,
                    req=ApproveCorporateActionRequest(preview_sha256=xcc_prev.preview_sha256 or ""),
                )
                xcc_appl = await app_svc.apply_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=xcc_prev.id,
                    req=ApplyCorporateActionRequest(preview_sha256=xcc_prev.preview_sha256 or ""),
                )
                assert len(xcc_appl.generated_transaction_ids) == 2

                # Prepare an APPROVED application for concurrent apply/reversal testing in separate sessions.
                conc_split_ca = await ev_svc.create_event(
                    user_id=owner_id,
                    req=CreateCorporateActionRequest(
                        instrument_id=inst_rights_dup.id,
                        action_type=CorporateActionType.SPLIT,
                        ex_date=date(2026, 6, 25),
                        ratio_numerator=Decimal("2"),
                        ratio_denominator=Decimal("1"),
                        external_event_key="rev8-conc-split",
                        event_status=CorporateActionEventStatus.VERIFIED,
                    ),
                )
                cs_prev = await app_svc.preview_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    corporate_action_id=conc_split_ca.id,
                    req=PreviewCorporateActionRequest(account_id=a_id),
                )
                await app_svc.approve_application(
                    user_id=owner_id,
                    portfolio_id=p_id,
                    application_id=cs_prev.id,
                    req=ApproveCorporateActionRequest(preview_sha256=cs_prev.preview_sha256 or ""),
                )
                cs_app_id = cs_prev.id
                cs_sha = cs_prev.preview_sha256 or ""

            # Rev 8 Finding 3 (P2): Two concurrent apply requests & two concurrent reversal requests.
            async def _run_conc_apply() -> CorporateActionApplicationOutput:
                async with factory() as s_c:
                    async with s_c.begin():
                        return await CorporateActionApplicationService(s_c).apply_application(
                            user_id=owner_id,
                            portfolio_id=p_id,
                            application_id=cs_app_id,
                            req=ApplyCorporateActionRequest(preview_sha256=cs_sha),
                        )

            res_a1, res_a2 = await asyncio.gather(_run_conc_apply(), _run_conc_apply())
            assert res_a1.application_status == "APPLIED"
            assert res_a2.application_status == "APPLIED"
            assert res_a1.generated_transaction_ids == res_a2.generated_transaction_ids
            assert len(res_a1.generated_transaction_ids) == 1

            async def _run_conc_rev() -> str:
                async with factory() as s_r:
                    try:
                        async with s_r.begin():
                            out = await CorporateActionApplicationService(s_r).reverse_application(
                                user_id=owner_id,
                                portfolio_id=p_id,
                                application_id=cs_app_id,
                                req=ReverseCorporateActionRequest(notes="Rev8 concurrent reversal"),
                            )
                            return out.application_status
                    except ImmutableRecordError:
                        return "ALREADY_REVERSED"

            rev_r1, rev_r2 = await asyncio.gather(_run_conc_rev(), _run_conc_rev())
            assert sorted([rev_r1, rev_r2]) == ["ALREADY_REVERSED", "REVERSED"]

            # Rev 9 (P2): mark_application_failed() acquires portfolio lock, refreshes state,
            # and never overwrites APPLIED or REVERSED (including under concurrent race).
            from app.core.exceptions import ConflictError as CoreConflictError

            async with factory() as s_chk_rev:
                with pytest.raises(CoreConflictError):
                    async with s_chk_rev.begin():
                        await CorporateActionApplicationService(s_chk_rev).mark_application_failed(
                            user_id=owner_id,
                            portfolio_id=p_id,
                            application_id=cs_app_id,
                            error_summary="Should not overwrite REVERSED",
                        )

            # Race apply_application() vs mark_application_failed() on a fresh APPROVED application.
            async with factory() as s_prep9:
                async with s_prep9.begin():
                    ev9_ca = await CorporateActionEventService(s_prep9).create_event(
                        user_id=owner_id,
                        req=CreateCorporateActionRequest(
                            instrument_id=inst_rights_dup.id,
                            action_type=CorporateActionType.SPLIT,
                            ex_date=date(2026, 6, 28),
                            ratio_numerator=Decimal("2"),
                            ratio_denominator=Decimal("1"),
                            external_event_key="rev9-race-apply-fail",
                            event_status=CorporateActionEventStatus.VERIFIED,
                        ),
                    )
                    p9 = await CorporateActionApplicationService(s_prep9).preview_application(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        corporate_action_id=ev9_ca.id,
                        req=PreviewCorporateActionRequest(account_id=a_id),
                    )
                    await CorporateActionApplicationService(s_prep9).approve_application(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        application_id=p9.id,
                        req=ApproveCorporateActionRequest(preview_sha256=p9.preview_sha256 or ""),
                    )
                    app9_id = p9.id
                    app9_sha = p9.preview_sha256 or ""

            async def _race_apply9() -> str:
                async with factory() as s_a9:
                    async with s_a9.begin():
                        out = await CorporateActionApplicationService(s_a9).apply_application(
                            user_id=owner_id,
                            portfolio_id=p_id,
                            application_id=app9_id,
                            req=ApplyCorporateActionRequest(preview_sha256=app9_sha),
                        )
                        return out.application_status

            async def _race_fail9() -> str:
                async with factory() as s_f9:
                    try:
                        async with s_f9.begin():
                            out = await CorporateActionApplicationService(s_f9).mark_application_failed(
                                user_id=owner_id,
                                portfolio_id=p_id,
                                application_id=app9_id,
                                error_summary="Simulated racing failure",
                            )
                            return out.application_status
                    except CoreConflictError:
                        return "CONFLICT_BLOCKED"

            r9_apply, r9_fail = await asyncio.gather(_race_apply9(), _race_fail9())
            assert r9_apply == "APPLIED"
            assert r9_fail in ("FAILED", "CONFLICT_BLOCKED")
            async with factory() as s_verify9:
                final9 = await CorporateActionApplicationService(s_verify9).get_application(
                    user_id=owner_id, portfolio_id=p_id, application_id=app9_id
                )
                assert final9.application_status == "APPLIED"

            # Rev 10 (P2): Cross-currency RIGHTS_ISSUE external duplicate matching converts issue price
            # into instrument currency using the FX snapshot (INR 4,200 / 86 = USD 48.8372093023).
            async with factory() as s_xc_dup:
                async with s_xc_dup.begin():
                    ext_xc_rights = await PostingService(s_xc_dup).post_transaction(
                        PostTransactionCommand(
                            user_id=owner_id,
                            portfolio_id=p_id,
                            account_id=a_id,
                            txn_type="BUY",
                            trade_date=date(2026, 7, 2),
                            settlement_date=date(2026, 7, 2),
                            settlement_status="CONFIRMED",
                            effective_at=datetime(2026, 7, 2, 10, 0, tzinfo=timezone.utc),
                            currency="USD",
                            fx_rate_to_base=Decimal("86.0000000000"),
                            gross_amount=Decimal("97.674419"),
                            net_amount=Decimal("97.674419"),
                            source_type="broker_sync",
                            idempotency_key="rev10-ext-xc-rights-buy",
                            legs=(
                                JournalLegInput(
                                    "ASSET_POSITION", "DEBIT", Decimal("97.674419"), "USD",
                                    fx_rate_to_base=Decimal("86.0000000000"),
                                    instrument_id=inst_rights_usd.id,
                                    quantity=Decimal("2"),
                                    unit_price=Decimal("48.8372095000"),
                                ),
                                JournalLegInput(
                                    "FX_GAIN_LOSS", "CREDIT", Decimal("97.674419"), "USD",
                                    fx_rate_to_base=Decimal("86.0000000000"),
                                ),
                                JournalLegInput(
                                    "FX_GAIN_LOSS", "DEBIT", Decimal("8400.00"), "INR",
                                    fx_rate_to_base=Decimal("1.0000000000"),
                                ),
                                JournalLegInput(
                                    "CASH", "CREDIT", Decimal("8400.00"), "INR",
                                    fx_rate_to_base=Decimal("1.0000000000"),
                                ),
                            ),
                        )
                    )
                    xc_dup_ca = await CorporateActionEventService(s_xc_dup).create_event(
                        user_id=owner_id,
                        req=CreateCorporateActionRequest(
                            instrument_id=inst_rights_usd.id,
                            action_type=CorporateActionType.RIGHTS_ISSUE,
                            ex_date=date(2026, 7, 2),
                            ratio_numerator=Decimal("1"),
                            ratio_denominator=Decimal("2"),
                            issue_price_per_unit=Decimal("4200"),
                            currency="INR",
                            external_event_key="rev10-xc-rights-dup-match",
                            event_status=CorporateActionEventStatus.VERIFIED,
                        ),
                    )
                    xc_dup_prev = await CorporateActionApplicationService(s_xc_dup).preview_application(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        corporate_action_id=xc_dup_ca.id,
                        req=PreviewCorporateActionRequest(account_id=a_id, subscribed_quantity=Decimal("2")),
                    )
                    assert xc_dup_prev.duplicate_check_status == "MATCHED_EXTERNAL_TXN"
                    assert xc_dup_prev.application_status == "SKIPPED_DUPLICATE"
                    assert xc_dup_prev.matched_external_txn_id == ext_xc_rights.transaction_id

                    # Rev 11 (P2): Two different currencies (EUR instrument vs USD subscription)
                    # with numerically equal FX rates (86.00) still use currency identity, not FX equality.
                    eq_cat2 = (
                        await s_xc_dup.execute(select(AssetCategory).where(AssetCategory.code == "IN_EQUITY"))
                    ).scalar_one()
                    inst_eur = FinancialInstrument(
                        category_id=eq_cat2.id,
                        canonical_symbol="REV11_EUR",
                        name="Rev11 EUR Equity",
                        exchange_code="XETR",
                        currency="EUR",
                        quantity_scale=0,
                        allows_fractional=False,
                        valuation_basis="market_close",
                        allows_short=False,
                    )
                    s_xc_dup.add(inst_eur)
                    await s_xc_dup.flush()
                    prov_id11 = (await s_xc_dup.execute(text("SELECT id FROM data_providers LIMIT 1"))).scalar_one()
                    now11 = datetime.now(timezone.utc)
                    s_xc_dup.add(
                        CurrencyExchangeRate(
                            base_currency="EUR",
                            quote_currency="INR",
                            rate_date=date(2026, 7, 5),
                            rate=Decimal("86.0000000000"),
                            rate_timestamp=now11,
                            rate_type="REFERENCE_EOD",
                            provider_id=prov_id11,
                            is_latest=True,
                            fetched_at=now11,
                        )
                    )
                    await s_xc_dup.flush()
                    await PostingService(s_xc_dup).post_transaction(
                        PostTransactionCommand(
                            user_id=owner_id,
                            portfolio_id=p_id,
                            account_id=a_id,
                            txn_type="BUY",
                            trade_date=date(2026, 6, 1),
                            settlement_date=date(2026, 6, 1),
                            settlement_status="CONFIRMED",
                            effective_at=datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc),
                            currency="EUR",
                            fx_rate_to_base=Decimal("86.0000000000"),
                            gross_amount=Decimal("400.00"),
                            net_amount=Decimal("400.00"),
                            source_type="manual",
                            idempotency_key="rev11-buy-eur-base",
                            legs=(
                                JournalLegInput(
                                    "ASSET_POSITION", "DEBIT", Decimal("400.00"), "EUR",
                                    fx_rate_to_base=Decimal("86.0000000000"),
                                    instrument_id=inst_eur.id, quantity=Decimal("4"), unit_price=Decimal("100.00"),
                                ),
                                JournalLegInput(
                                    "CASH", "CREDIT", Decimal("400.00"), "EUR",
                                    fx_rate_to_base=Decimal("86.0000000000"),
                                ),
                            ),
                        )
                    )
                    ext_eur_usd = await PostingService(s_xc_dup).post_transaction(
                        PostTransactionCommand(
                            user_id=owner_id,
                            portfolio_id=p_id,
                            account_id=a_id,
                            txn_type="BUY",
                            trade_date=date(2026, 7, 5),
                            settlement_date=date(2026, 7, 5),
                            settlement_status="CONFIRMED",
                            effective_at=datetime(2026, 7, 5, 10, 0, tzinfo=timezone.utc),
                            currency="EUR",
                            fx_rate_to_base=Decimal("86.0000000000"),
                            gross_amount=Decimal("100.00"),
                            net_amount=Decimal("100.00"),
                            source_type="broker_sync",
                            idempotency_key="rev11-ext-eur-usd-rights",
                            legs=(
                                JournalLegInput(
                                    "ASSET_POSITION", "DEBIT", Decimal("100.00"), "EUR",
                                    fx_rate_to_base=Decimal("86.0000000000"),
                                    instrument_id=inst_eur.id, quantity=Decimal("2"), unit_price=Decimal("50.00"),
                                ),
                                JournalLegInput(
                                    "FX_GAIN_LOSS", "CREDIT", Decimal("100.00"), "EUR",
                                    fx_rate_to_base=Decimal("86.0000000000"),
                                ),
                                JournalLegInput(
                                    "FX_GAIN_LOSS", "DEBIT", Decimal("100.00"), "USD",
                                    fx_rate_to_base=Decimal("86.0000000000"),
                                ),
                                JournalLegInput(
                                    "CASH", "CREDIT", Decimal("100.00"), "USD",
                                    fx_rate_to_base=Decimal("86.0000000000"),
                                ),
                            ),
                        )
                    )
                    eq_fx_ca = await CorporateActionEventService(s_xc_dup).create_event(
                        user_id=owner_id,
                        req=CreateCorporateActionRequest(
                            instrument_id=inst_eur.id,
                            action_type=CorporateActionType.RIGHTS_ISSUE,
                            ex_date=date(2026, 7, 5),
                            ratio_numerator=Decimal("1"),
                            ratio_denominator=Decimal("2"),
                            issue_price_per_unit=Decimal("50"),
                            currency="USD",
                            external_event_key="rev11-eq-fx-rights-dup",
                            event_status=CorporateActionEventStatus.VERIFIED,
                        ),
                    )
                    eq_fx_prev = await CorporateActionApplicationService(s_xc_dup).preview_application(
                        user_id=owner_id,
                        portfolio_id=p_id,
                        corporate_action_id=eq_fx_ca.id,
                        req=PreviewCorporateActionRequest(account_id=a_id, subscribed_quantity=Decimal("2")),
                    )
                    assert eq_fx_prev.duplicate_check_status == "MATCHED_EXTERNAL_TXN"
                    assert eq_fx_prev.application_status == "SKIPPED_DUPLICATE"
                    assert eq_fx_prev.matched_external_txn_id == ext_eur_usd.transaction_id

            async with factory() as session:
                assert (await verify_audit_chain(session)).valid is True
    finally:
        await dispose_db()
