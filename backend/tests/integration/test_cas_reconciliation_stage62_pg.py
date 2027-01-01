"""PostgreSQL 18 integration tests for Stage A6.2 CAS import reconciliation."""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from app.accounting.schemas.corporate_actions import (
    ApplyCorporateActionRequest,
    ApproveCorporateActionRequest,
    PreviewCorporateActionRequest,
)
from app.accounting.services.commands import (
    JournalLegInput,
    PostTransactionCommand,
    ReverseTransactionCommand,
)
from app.accounting.services.corporate_action_service import CorporateActionApplicationService
from app.accounting.services.posting_service import PostingService
from app.accounting.services.reversal_service import ReversalService
from app.accounting.types import (
    CorporateActionType,
    EntryAccountType,
    EntryDirection,
    SettlementStatus,
    SourceType,
    TxnType,
)
from app.core.security import create_access_token, hash_password
from app.db.models.accounting import (
    Account,
    AssetCategory,
    CorporateAction,
    ExternalImport,
    FinancialInstrument,
    ImportRecord,
    InstrumentIdentifier,
    Portfolio,
    PositionSnapshot,
    TaxLot,
    TaxLotDisposal,
    Transaction,
    TransactionEntry,
)
from app.db.models.audit import AuditEvent
from app.db.models.user import AuthSession, User
from app.main import create_app
from httpx import ASGITransport, AsyncClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import TEST_JWT_SECRET, make_test_settings

pytestmark = pytest.mark.integration

_PREFIX = "/api/v1"


def _make_pdf(lines: list[str], *, password: str | None = None) -> bytes:
    writer = PdfWriter()
    font_ref = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    page = writer.add_blank_page(width=612, height=792)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    ops = ["BT", "/F1 10 Tf", "50 750 Td", "12 TL"]
    for line in lines:
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ops.append(f"({escaped}) Tj T*")
    ops.append("ET")
    stream = DecodedStreamObject()
    stream.set_data("\n".join(ops).encode("latin-1", errors="replace"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    if password is not None:
        writer.encrypt(password)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


async def _protected_ledger_snapshot(session: AsyncSession) -> str:
    """Serialize all protected ledger and projection tables deterministically."""
    tables = (
        (Transaction, Transaction.id),
        (TransactionEntry, TransactionEntry.id),
        (TaxLot, TaxLot.id),
        (TaxLotDisposal, TaxLotDisposal.id),
        (PositionSnapshot, PositionSnapshot.id),
    )
    dump: dict[str, list[dict[str, object]]] = {}
    for model, order_col in tables:
        rows = (await session.execute(select(model).order_by(order_col.asc()))).scalars().all()
        cols = [c.key for c in model.__table__.columns]
        dump[model.__tablename__] = [
            {c: repr(getattr(r, c)) for c in cols} for r in rows
        ]
    return json.dumps(dump, sort_keys=True)


async def _seed_stage62(engine: AsyncEngine) -> dict[str, object]:
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    owner_id, other_id = uuid4(), uuid4()
    owner_sess, other_sess = uuid4(), uuid4()
    port_id, other_port_id = uuid4(), uuid4()
    acct_mf_id, acct_demat_id, other_acct_id = uuid4(), uuid4(), uuid4()
    inst_mf_id, inst_eq_id, inst_dem_child_id, inst_extra_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )

    async with factory() as s:
        async with s.begin():
            await s.execute(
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
            s.add_all(
                [
                    User(
                        id=owner_id,
                        email="a62_owner@riaan.local",
                        display_name="A62 Owner",
                        password_hash=pw,
                        role="owner",
                        is_active=True,
                    ),
                    User(
                        id=other_id,
                        email="a62_other@riaan.local",
                        display_name="A62 Other",
                        password_hash=pw,
                        role="owner",
                        is_active=True,
                    ),
                ]
            )
            await s.flush()
            s.add_all(
                [
                    AuthSession(
                        id=owner_sess,
                        user_id=owner_id,
                        refresh_token_hash="h_a62_owner",
                        expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
                    ),
                    AuthSession(
                        id=other_sess,
                        user_id=other_id,
                        refresh_token_hash="h_a62_other",
                        expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
                    ),
                    Portfolio(
                        id=port_id,
                        user_id=owner_id,
                        name="A62 Portfolio",
                        base_currency="INR",
                    ),
                    Portfolio(
                        id=other_port_id,
                        user_id=other_id,
                        name="Other Portfolio",
                        base_currency="INR",
                    ),
                ]
            )
            await s.flush()
            s.add_all(
                [
                    Account(
                        id=acct_mf_id,
                        user_id=owner_id,
                        portfolio_id=port_id,
                        label="CAMS Folio 1",
                        account_type="mf_folio",
                        institution_name="CAMS",
                        base_currency="INR",
                        metadata_json={"folio": "91029384/12"},
                    ),
                    Account(
                        id=acct_demat_id,
                        user_id=owner_id,
                        portfolio_id=port_id,
                        label="Demat Equity",
                        account_type="demat_equity",
                        institution_name="NSDL",
                        base_currency="INR",
                    ),
                    Account(
                        id=other_acct_id,
                        user_id=other_id,
                        portfolio_id=other_port_id,
                        label="Foreign Account",
                        account_type="mf_folio",
                        institution_name="CAMS",
                        base_currency="INR",
                    ),
                ]
            )
            cat_mf = (
                await s.execute(
                    select(AssetCategory).where(AssetCategory.code == "IN_MUTUAL_FUND")
                )
            ).scalar_one()
            cat_eq = (
                await s.execute(select(AssetCategory).where(AssetCategory.code == "IN_EQUITY"))
            ).scalar_one()
            s.add_all(
                [
                    FinancialInstrument(
                        id=inst_mf_id,
                        category_id=cat_mf.id,
                        canonical_symbol="INF209K01157",
                        name="Nifty 50 Index Fund",
                        exchange_code="AMFI",
                        currency="INR",
                        allows_fractional=True,
                        quantity_scale=4,
                        valuation_basis="nav_eod",
                        allows_short=False,
                        is_active=True,
                    ),
                    FinancialInstrument(
                        id=inst_extra_id,
                        category_id=cat_mf.id,
                        canonical_symbol="INF846K01EW2",
                        name="Flexi Cap Fund",
                        exchange_code="AMFI",
                        currency="INR",
                        allows_fractional=True,
                        quantity_scale=4,
                        valuation_basis="nav_eod",
                        allows_short=False,
                        is_active=True,
                    ),
                    FinancialInstrument(
                        id=inst_eq_id,
                        category_id=cat_eq.id,
                        canonical_symbol="INE002A01018",
                        name="Reliance Industries",
                        exchange_code="NSE",
                        currency="INR",
                        allows_fractional=False,
                        quantity_scale=0,
                        valuation_basis="market_close",
                        allows_short=False,
                        is_active=True,
                    ),
                    FinancialInstrument(
                        id=inst_dem_child_id,
                        category_id=cat_eq.id,
                        canonical_symbol="INE758E01017",
                        name="Jio Financial",
                        exchange_code="NSE",
                        currency="INR",
                        allows_fractional=False,
                        quantity_scale=0,
                        valuation_basis="market_close",
                        allows_short=False,
                        is_active=True,
                    ),
                ]
            )
            await s.flush()
            s.add_all(
                [
                    InstrumentIdentifier(
                        instrument_id=inst_mf_id,
                        id_type="isin",
                        id_value="INF209K01157",
                        is_primary=True,
                    ),
                    InstrumentIdentifier(
                        instrument_id=inst_extra_id,
                        id_type="isin",
                        id_value="INF846K01EW2",
                        is_primary=True,
                    ),
                    InstrumentIdentifier(
                        instrument_id=inst_eq_id,
                        id_type="isin",
                        id_value="INE002A01018",
                        is_primary=True,
                    ),
                    InstrumentIdentifier(
                        instrument_id=inst_dem_child_id,
                        id_type="isin",
                        id_value="INE758E01017",
                        is_primary=True,
                    ),
                ]
            )

    owner_tok, _ = create_access_token(
        user_id=owner_id, session_id=owner_sess, role="owner", secret_key=TEST_JWT_SECRET
    )
    return {
        "owner_id": owner_id,
        "other_id": other_id,
        "port_id": port_id,
        "other_acct_id": other_acct_id,
        "acct_mf_id": acct_mf_id,
        "acct_demat_id": acct_demat_id,
        "inst_mf_id": inst_mf_id,
        "inst_extra_id": inst_extra_id,
        "inst_eq_id": inst_eq_id,
        "inst_dem_child_id": inst_dem_child_id,
        "headers": {"Authorization": f"Bearer {owner_tok}"},
    }


async def test_a62_cas_reconciliation_corporate_actions_reversals_folios_and_immutability_pg(
    db_engine: AsyncEngine,
) -> None:
    ctx = await _seed_stage62(db_engine)
    owner_id: UUID = ctx["owner_id"]  # type: ignore[assignment]
    port_id: UUID = ctx["port_id"]  # type: ignore[assignment]
    other_acct_id: UUID = ctx["other_acct_id"]  # type: ignore[assignment]
    acct_mf_id: UUID = ctx["acct_mf_id"]  # type: ignore[assignment]
    acct_demat_id: UUID = ctx["acct_demat_id"]  # type: ignore[assignment]
    inst_mf_id: UUID = ctx["inst_mf_id"]  # type: ignore[assignment]
    inst_extra_id: UUID = ctx["inst_extra_id"]  # type: ignore[assignment]
    inst_eq_id: UUID = ctx["inst_eq_id"]  # type: ignore[assignment]
    inst_dem_child_id: UUID = ctx["inst_dem_child_id"]  # type: ignore[assignment]
    headers: dict[str, str] = ctx["headers"]  # type: ignore[assignment]

    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    # 1. Seed ledger history:
    #    - MF account: deposit, BUY 50 units of inst_extra_id (not in CAS -> MISSING_IN_EXTERNAL),
    #      plus BUY 10 units of inst_mf_id on 2025-01-04 then REVERSED on 2025-02-05 (after 2025-01-31!).
    #    - Demat account: BUY 100 units of inst_eq_id on 2025-01-02, SPLIT 2:1 on 2025-01-15 (= 200 units),
    #      and DEMERGER on 2025-02-10 (after 2025-01-31!).
    async with factory() as s:
        async with s.begin():
            poster = PostingService(s)
            for acct_id, key, amt in [
                (acct_mf_id, "dep-mf", Decimal("500000.00")),
                (acct_demat_id, "dep-demat", Decimal("500000.00")),
            ]:
                await poster.post_transaction(
                    PostTransactionCommand(
                        user_id=owner_id,
                        portfolio_id=port_id,
                        account_id=acct_id,
                        txn_type=TxnType.DEPOSIT,
                        trade_date=date(2025, 1, 1),
                        settlement_date=date(2025, 1, 1),
                        settlement_status=SettlementStatus.CONFIRMED,
                        effective_at=datetime(2025, 1, 1, 9, 0, tzinfo=timezone.utc),
                        currency="INR",
                        fx_rate_to_base=Decimal("1"),
                        gross_amount=amt,
                        net_amount=amt,
                        is_external_cash_flow=True,
                        source_type=SourceType.MANUAL,
                        idempotency_key=key,
                        legs=(
                            JournalLegInput(EntryAccountType.CASH, EntryDirection.DEBIT, amt, "INR"),
                            JournalLegInput(
                                EntryAccountType.EXTERNAL_CAPITAL,
                                EntryDirection.CREDIT,
                                amt,
                                "INR",
                            ),
                        ),
                    )
                )

            # Extra MF holding absent from CAS -> MISSING_IN_EXTERNAL
            await poster.post_transaction(
                PostTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=port_id,
                    account_id=acct_mf_id,
                    txn_type=TxnType.BUY,
                    trade_date=date(2025, 1, 3),
                    settlement_date=date(2025, 1, 3),
                    settlement_status=SettlementStatus.CONFIRMED,
                    effective_at=datetime(2025, 1, 3, 10, 0, tzinfo=timezone.utc),
                    currency="INR",
                    fx_rate_to_base=Decimal("1"),
                    gross_amount=Decimal("5000.00"),
                    net_amount=Decimal("5000.00"),
                    source_type=SourceType.MANUAL,
                    idempotency_key="buy-extra-mf",
                    legs=(
                        JournalLegInput(
                            EntryAccountType.ASSET_POSITION,
                            EntryDirection.DEBIT,
                            Decimal("5000.00"),
                            "INR",
                            instrument_id=inst_extra_id,
                            quantity=Decimal("50"),
                            unit_price=Decimal("100"),
                        ),
                        JournalLegInput(
                            EntryAccountType.CASH,
                            EntryDirection.CREDIT,
                            Decimal("5000.00"),
                            "INR",
                        ),
                    ),
                )
            )

            # Reversal timing test: BUY 10 units on 2025-01-04, reversed on 2025-02-05
            rev_buy = await poster.post_transaction(
                PostTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=port_id,
                    account_id=acct_mf_id,
                    txn_type=TxnType.BUY,
                    trade_date=date(2025, 1, 4),
                    settlement_date=date(2025, 1, 4),
                    settlement_status=SettlementStatus.CONFIRMED,
                    effective_at=datetime(2025, 1, 4, 10, 0, tzinfo=timezone.utc),
                    currency="INR",
                    fx_rate_to_base=Decimal("1"),
                    gross_amount=Decimal("1000.00"),
                    net_amount=Decimal("1000.00"),
                    source_type=SourceType.MANUAL,
                    idempotency_key="buy-to-reverse",
                    legs=(
                        JournalLegInput(
                            EntryAccountType.ASSET_POSITION,
                            EntryDirection.DEBIT,
                            Decimal("1000.00"),
                            "INR",
                            instrument_id=inst_mf_id,
                            quantity=Decimal("10"),
                            unit_price=Decimal("100"),
                        ),
                        JournalLegInput(
                            EntryAccountType.CASH,
                            EntryDirection.CREDIT,
                            Decimal("1000.00"),
                            "INR",
                        ),
                    ),
                )
            )
            await ReversalService(s).reverse_transaction(
                ReverseTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=port_id,
                    transaction_id=rev_buy.transaction_id,
                    notes="Duplicate manual entry reversed after statement date",
                    idempotency_key="rev-after-jan31",
                )
            )

            # Demat equity BUY 100 @ 1000 on 2025-01-02
            await poster.post_transaction(
                PostTransactionCommand(
                    user_id=owner_id,
                    portfolio_id=port_id,
                    account_id=acct_demat_id,
                    txn_type=TxnType.BUY,
                    trade_date=date(2025, 1, 2),
                    settlement_date=date(2025, 1, 2),
                    settlement_status=SettlementStatus.CONFIRMED,
                    effective_at=datetime(2025, 1, 2, 10, 0, tzinfo=timezone.utc),
                    currency="INR",
                    fx_rate_to_base=Decimal("1"),
                    gross_amount=Decimal("100000.00"),
                    net_amount=Decimal("100000.00"),
                    source_type=SourceType.MANUAL,
                    idempotency_key="buy-eq-100",
                    legs=(
                        JournalLegInput(
                            EntryAccountType.ASSET_POSITION,
                            EntryDirection.DEBIT,
                            Decimal("100000.00"),
                            "INR",
                            instrument_id=inst_eq_id,
                            quantity=Decimal("100"),
                            unit_price=Decimal("1000"),
                        ),
                        JournalLegInput(
                            EntryAccountType.CASH,
                            EntryDirection.CREDIT,
                            Decimal("100000.00"),
                            "INR",
                        ),
                    ),
                )
            )

        # Apply SPLIT (2:1) on 2025-01-15 -> 100 becomes 200 units as of 2025-01-31
        ca_svc = CorporateActionApplicationService(s)
        async with s.begin():
            split_ca = CorporateAction(
                instrument_id=inst_eq_id,
                action_type=CorporateActionType.SPLIT.value,
                ex_date=date(2025, 1, 15),
                ratio_numerator=Decimal("2"),
                ratio_denominator=Decimal("1"),
                source_type="manual",
                external_event_key="split-jan15",
            )
            s.add(split_ca)
            await s.flush()
            split_app = await ca_svc.preview_application(
                user_id=owner_id,
                portfolio_id=port_id,
                corporate_action_id=split_ca.id,
                req=PreviewCorporateActionRequest(account_id=acct_demat_id),
            )
            await ca_svc.approve_application(
                user_id=owner_id,
                portfolio_id=port_id,
                application_id=split_app.id,
                req=ApproveCorporateActionRequest(preview_sha256=split_app.preview_sha256),
            )
            await ca_svc.apply_application(
                user_id=owner_id,
                portfolio_id=port_id,
                application_id=split_app.id,
                req=ApplyCorporateActionRequest(preview_sha256=split_app.preview_sha256),
            )

            # Apply DEMERGER on 2025-02-10 (after 2025-01-31!) -> must NOT affect 2025-01-31 reconstruction
            dem_ca = CorporateAction(
                instrument_id=inst_eq_id,
                target_instrument_id=inst_dem_child_id,
                action_type=CorporateActionType.DEMERGER.value,
                ex_date=date(2025, 2, 10),
                ratio_numerator=Decimal("1"),
                ratio_denominator=Decimal("1"),
                cost_allocation_ratio=Decimal("0.25"),
                source_type="manual",
                external_event_key="demerger-feb10",
            )
            s.add(dem_ca)
            await s.flush()
            dem_app = await ca_svc.preview_application(
                user_id=owner_id,
                portfolio_id=port_id,
                corporate_action_id=dem_ca.id,
                req=PreviewCorporateActionRequest(account_id=acct_demat_id),
            )
            await ca_svc.approve_application(
                user_id=owner_id,
                portfolio_id=port_id,
                application_id=dem_app.id,
                req=ApproveCorporateActionRequest(preview_sha256=dem_app.preview_sha256),
            )
            await ca_svc.apply_application(
                user_id=owner_id,
                portfolio_id=port_id,
                application_id=dem_app.id,
                req=ApplyCorporateActionRequest(preview_sha256=dem_app.preview_sha256),
            )

            # Seed stale PositionSnapshot for inst_mf_id on 2025-01-01 (before 2025-01-04 txn!)
            s.add(
                PositionSnapshot(
                    user_id=owner_id,
                    portfolio_id=port_id,
                    account_id=acct_mf_id,
                    instrument_id=inst_mf_id,
                    as_of_date=date(2025, 1, 1),
                    quantity=Decimal("0"),
                    cost_basis_native=Decimal("0"),
                    cost_basis_base=Decimal("0"),
                    native_currency="INR",
                    base_currency="INR",
                    freshness_status="FRESH",
                    valuation_status="COMPLETE",
                    recomputed_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
                )
            )

    pdf_secret = "A62_SECRET_PW"
    cas_pdf = _make_pdf(
        [
            "CAMS Consolidated Account Statement",
            "01-Jan-2025 to 31-Jan-2025",
            "Folio No: 91029384/12",
            "Nifty 50 Index Fund - ISIN: INF209K01157",
            "05-Jan-2025 | SIP Purchase | 10,000.00 | 100.000 | 100.0000",
            "Closing Unit Balance: 110.000",
            "Total Cost Value: 11,000.00",
            "Market Value on 31-Jan-2025: 11,550.00",
        ],
        password=pdf_secret,
    )

    with tempfile.TemporaryDirectory() as tmp_dir:
        app = create_app(
            settings=make_test_settings(
                vault_dir=str(Path(tmp_dir) / "vault"),
                database_url=str(db_engine.url.render_as_string(hide_password=False)),
            )
        )
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                # 2. Upload, parse, and selectively commit CAS PDF
                up = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports",
                    params={
                        "source_type": "cas_cams",
                        "original_filename": "cams_a62.pdf",
                        "account_id": str(acct_mf_id),
                    },
                    headers={**headers, "content-type": "application/pdf"},
                    content=cas_pdf,
                )
                assert up.status_code == 201
                imp_id = up.json()["data"]["id"]

                parsed = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{imp_id}/parse",
                    headers={**headers, "X-PDF-Password": pdf_secret},
                )
                assert parsed.status_code == 200

                committed = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{imp_id}/commit",
                    headers=headers,
                    json={"decisions": []},
                )
                assert committed.status_code == 200

                # Remove post-Jan-1 snapshots for inst_mf_id to simulate stale projection before reconciliation
                async with factory() as s:
                    async with s.begin():
                        await s.execute(
                            text(
                                "DELETE FROM position_snapshots "
                                "WHERE instrument_id = :iid AND as_of_date > '2025-01-01'"
                            ),
                            {"iid": inst_mf_id},
                        )

                # Take ledger snapshot BEFORE reconciliation
                async with factory() as s:
                    before_snap = await _protected_ledger_snapshot(s)

                # 3. Stale PositionSnapshot -> include_cost_basis=True fails closed (422)
                stale_cb = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{imp_id}/reconcile",
                    headers=headers,
                    json={"include_cost_basis": True},
                )
                assert stale_cb.status_code == 422, stale_cb.text

                # 4. Concurrent reconciliation requests -> deterministic, unique records
                r1, r2 = await asyncio.gather(
                    client.post(
                        f"{_PREFIX}/portfolios/{port_id}/imports/{imp_id}/reconcile",
                        headers=headers,
                        json={"include_cost_basis": False},
                    ),
                    client.post(
                        f"{_PREFIX}/portfolios/{port_id}/imports/{imp_id}/reconcile",
                        headers=headers,
                        json={"include_cost_basis": False},
                    ),
                )
                assert r1.status_code == 200 and r2.status_code == 200
                d1, d2 = r1.json()["data"], r2.json()["data"]
                assert sorted([d1["created_count"], d2["created_count"]]) == [0, 1]
                assert sorted([d1["reused_count"], d2["reused_count"]]) == [0, 1]
                assert d1["counts_by_scope"] == {"HOLDING_QTY": 1}
                assert d1["counts_by_status"] == {"MATCHED": 1}
                qty_rec = next(
                    r for r in d1["records"] if r["reconciliation_scope"] == "HOLDING_QTY"
                )
                assert Decimal(qty_rec["ledger_value"]) == Decimal("110")
                # Masked folio (****4/12) remains UNVERIFIED even with external_position_key present
                assert qty_rec["folio_verification_status"] == "UNVERIFIED"

                # 5. Unmasked folio matching Account.metadata_json["folio"] -> VERIFIED +
                #    MISSING_IN_EXTERNAL emitted, and resolution preserved on rerun.
                ver_imp_id = uuid4()
                async with factory() as s:
                    async with s.begin():
                        s.add(
                            ExternalImport(
                                id=ver_imp_id,
                                user_id=owner_id,
                                portfolio_id=port_id,
                                account_id=acct_mf_id,
                                source_type="cas_cams",
                                original_filename="verified_folio.pdf",
                                file_sha256="c" * 64,
                                file_size_bytes=100,
                                parser_version="cas_cams_v1",
                                status="VALIDATED",
                                total_rows=1,
                                valid_rows=1,
                            )
                        )
                        await s.flush()
                        s.add(
                            ImportRecord(
                                import_id=ver_imp_id,
                                user_id=owner_id,
                                portfolio_id=port_id,
                                row_number=1,
                                record_kind="holding_snapshot",
                                raw_payload_encrypted="enc",
                                normalized_json={
                                    "record_kind": "holding_snapshot",
                                    "statement_date": "2025-01-31",
                                    "folio_number": "91029384/12",
                                    "closing_units": "110.000",
                                    "instrument_id": str(inst_mf_id),
                                    "external_position_key": "cas_cams:INF209K01157:ver1",
                                },
                                status="VALID",
                            )
                        )
                ver_resp = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{ver_imp_id}/reconcile",
                    headers=headers,
                    json={"include_cost_basis": False},
                )
                assert ver_resp.status_code == 200
                ver_data = ver_resp.json()["data"]
                assert ver_data["counts_by_scope"] == {
                    "HOLDING_QTY": 1,
                    "MISSING_IN_EXTERNAL": 1,
                }
                assert ver_data["counts_by_status"] == {
                    "MATCHED": 1,
                    "DISCREPANCY_OPEN": 1,
                }
                miss_rec = next(
                    r
                    for r in ver_data["records"]
                    if r["reconciliation_scope"] == "MISSING_IN_EXTERNAL"
                )
                assert miss_rec["folio_verification_status"] == "VERIFIED"
                res_resp = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/reconciliation/records/{miss_rec['id']}/resolve",
                    headers=headers,
                    json={
                        "resolution_status": "ACCEPTED_VARIANCE",
                        "resolution_notes": "Held in separate paper folio",
                    },
                )
                assert res_resp.status_code == 200

                rerun = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{ver_imp_id}/reconcile",
                    headers=headers,
                    json={"include_cost_basis": False},
                )
                assert rerun.status_code == 200
                assert rerun.json()["data"]["preserved_resolved_count"] == 1
                assert rerun.json()["data"]["reused_count"] == 1

                # 6. Corporate-action reconstruction check via NSDL multi-folio import (2025-01-31)
                #    acct_demat_id has 200 units of inst_eq_id on 2025-01-31 (100 * 2:1 split; Feb 10 demerger excluded)
                nsdl_pdf = _make_pdf(
                    [
                        "NSDL Consolidated Account Statement",
                        "01-Jan-2025 to 31-Jan-2025",
                        "DP ID: IN300123 Client ID: 45678901",
                        "INE002A01018 | RELIANCE INDUSTRIES LTD | 200.000 | 2,50,000.00",
                    ]
                )
                nsdl_up = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports",
                    params={
                        "source_type": "cas_nsdl_cdsl",
                        "original_filename": "nsdl_jan2025.pdf",
                    },
                    headers={**headers, "content-type": "application/pdf"},
                    content=nsdl_pdf,
                )
                assert nsdl_up.status_code == 201
                nsdl_id = nsdl_up.json()["data"]["id"]
                assert (
                    await client.post(
                        f"{_PREFIX}/portfolios/{port_id}/imports/{nsdl_id}/parse",
                        headers=headers,
                    )
                ).status_code == 200

                nsdl_recs = (
                    await client.get(
                        f"{_PREFIX}/portfolios/{port_id}/imports/{nsdl_id}/records",
                        headers=headers,
                    )
                ).json()["data"]
                nsdl_ext_key = nsdl_recs[0]["normalized_json"]["external_position_key"]
                nsdl_dp_ref = nsdl_recs[0]["normalized_json"]["depository_account_ref"]

                # Mapping collision (ext_key and dp_ref -> different accounts) -> 422, 0 rows
                coll = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{nsdl_id}/reconcile",
                    headers=headers,
                    json={
                        "folio_account_map": {
                            nsdl_ext_key: str(acct_demat_id),
                            nsdl_dp_ref: str(acct_mf_id),
                        }
                    },
                )
                assert coll.status_code == 422

                # Cross-portfolio account injection -> 404
                foreign = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{nsdl_id}/reconcile",
                    headers=headers,
                    json={"folio_account_map": {nsdl_ext_key: str(other_acct_id)}},
                )
                assert foreign.status_code == 404

                # Valid multi-folio mapping -> MATCHED (200 == 200, split counted once, Feb demerger excluded)
                nsdl_rec = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{nsdl_id}/reconcile",
                    headers=headers,
                    json={"folio_account_map": {nsdl_ext_key: str(acct_demat_id)}},
                )
                assert nsdl_rec.status_code == 200
                assert nsdl_rec.json()["data"]["counts_by_status"] == {"MATCHED": 1}

                # Changing mapping on rerun -> 409 Conflict
                changed_map = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{nsdl_id}/reconcile",
                    headers=headers,
                    json={"folio_account_map": {nsdl_ext_key: str(acct_mf_id)}},
                )
                assert changed_map.status_code == 409

                # 7. Unverified single-account import (no metadata_json folio on acct_demat_id)
                #    does NOT emit MISSING_IN_EXTERNAL even if acct_demat_id has other holdings.
                unverified_pdf = _make_pdf(
                    [
                        "CAMS Consolidated Account Statement",
                        "01-Jan-2025 to 31-Jan-2025",
                        "Folio No: 99998888",
                        "Nifty 50 Index Fund - ISIN: INF209K01157",
                        "Closing Unit Balance: 10.000",
                    ]
                )
                unv_up = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports",
                    params={
                        "source_type": "cas_cams",
                        "original_filename": "unverified_single.pdf",
                        "account_id": str(acct_demat_id),
                    },
                    headers={**headers, "content-type": "application/pdf"},
                    content=unverified_pdf,
                )
                assert unv_up.status_code == 201
                unv_id = unv_up.json()["data"]["id"]
                assert (
                    await client.post(
                        f"{_PREFIX}/portfolios/{port_id}/imports/{unv_id}/parse",
                        headers=headers,
                    )
                ).status_code == 200
                unv_rec = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{unv_id}/reconcile",
                    headers=headers,
                    json={},
                )
                assert unv_rec.status_code == 200
                assert "MISSING_IN_EXTERNAL" not in unv_rec.json()["data"]["counts_by_scope"]
                assert (
                    unv_rec.json()["data"]["records"][0]["folio_verification_status"]
                    == "UNVERIFIED"
                )

                # 8. Mixed statement dates -> 422
                mixed_imp_id = uuid4()
                async with factory() as s:
                    async with s.begin():
                        s.add(
                            ExternalImport(
                                id=mixed_imp_id,
                                user_id=owner_id,
                                portfolio_id=port_id,
                                account_id=acct_mf_id,
                                source_type="cas_cams",
                                original_filename="mixed.pdf",
                                file_sha256="a" * 64,
                                file_size_bytes=100,
                                parser_version="cas_cams_v1",
                                status="VALIDATED",
                                total_rows=2,
                                valid_rows=2,
                            )
                        )
                        await s.flush()
                        for rno, sdate in [(1, "2025-01-31"), (2, "2025-02-28")]:
                            s.add(
                                ImportRecord(
                                    import_id=mixed_imp_id,
                                    user_id=owner_id,
                                    portfolio_id=port_id,
                                    row_number=rno,
                                    record_kind="holding_snapshot",
                                    raw_payload_encrypted="enc",
                                    normalized_json={
                                        "record_kind": "holding_snapshot",
                                        "statement_date": sdate,
                                        "closing_units": "10",
                                        "instrument_id": str(inst_mf_id),
                                        "external_position_key": f"k:{rno}",
                                    },
                                    status="VALID",
                                )
                            )
                mixed_resp = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{mixed_imp_id}/reconcile",
                    headers=headers,
                    json={},
                )
                assert mixed_resp.status_code == 422

                # Verify ledger & tax-lot immutability across #3..#8
                async with factory() as s:
                    assert await _protected_ledger_snapshot(s) == before_snap

                # 8b. Masked folio with X characters remains UNVERIFIED (never MISMATCH)
                #     and MISSING_FX is propagated when cost-basis FX rate is unavailable.
                masked_acct_id = uuid4()
                usd_inst_id = uuid4()
                masked_imp_id = uuid4()
                async with factory() as s:
                    async with s.begin():
                        s.add(
                            Account(
                                id=masked_acct_id,
                                user_id=owner_id,
                                portfolio_id=port_id,
                                label="Masked Folio Account",
                                account_type="mf_folio",
                                institution_name="CAMS",
                                base_currency="INR",
                                metadata_json={"folio": "99991234"},
                            )
                        )
                        cat_eq_row = (
                            await s.execute(
                                select(AssetCategory).where(AssetCategory.code == "IN_EQUITY")
                            )
                        ).scalar_one()
                        s.add(
                            FinancialInstrument(
                                id=usd_inst_id,
                                category_id=cat_eq_row.id,
                                canonical_symbol="US_TECH_TEST",
                                name="US Tech ETF",
                                exchange_code="NASDAQ",
                                currency="USD",
                                allows_fractional=True,
                                quantity_scale=4,
                                valuation_basis="market_close",
                                allows_short=False,
                                is_active=True,
                            )
                        )
                        await s.flush()
                        s.add(
                            PositionSnapshot(
                                user_id=owner_id,
                                portfolio_id=port_id,
                                account_id=masked_acct_id,
                                instrument_id=usd_inst_id,
                                as_of_date=date(2025, 1, 31),
                                quantity=Decimal("10"),
                                cost_basis_native=Decimal("1000"),
                                cost_basis_base=Decimal("85000"),
                                native_currency="USD",
                                base_currency="INR",
                                freshness_status="FRESH",
                                valuation_status="COMPLETE",
                                recomputed_at=datetime(2025, 1, 31, tzinfo=timezone.utc),
                            )
                        )
                        s.add(
                            ExternalImport(
                                id=masked_imp_id,
                                user_id=owner_id,
                                portfolio_id=port_id,
                                account_id=masked_acct_id,
                                source_type="cas_cams",
                                original_filename="masked_fx.pdf",
                                file_sha256="b" * 64,
                                file_size_bytes=100,
                                parser_version="cas_cams_v1",
                                status="VALIDATED",
                                total_rows=1,
                                valid_rows=1,
                            )
                        )
                        await s.flush()
                        s.add(
                            ImportRecord(
                                import_id=masked_imp_id,
                                user_id=owner_id,
                                portfolio_id=port_id,
                                row_number=1,
                                record_kind="holding_snapshot",
                                raw_payload_encrypted="enc",
                                normalized_json={
                                    "record_kind": "holding_snapshot",
                                    "statement_date": "2025-01-31",
                                    "folio_number": "XXXX1234",
                                    "closing_units": "10",
                                    "cost_basis": "85000",
                                    "currency": "EUR",
                                    "instrument_id": str(usd_inst_id),
                                    "external_position_key": "cas_cams:US_TECH_TEST:masked1",
                                },
                                status="VALID",
                            )
                        )

                async with factory() as s:
                    before_8b_snap = await _protected_ledger_snapshot(s)

                masked_fx_resp = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{masked_imp_id}/reconcile",
                    headers=headers,
                    json={"include_cost_basis": True},
                )
                assert masked_fx_resp.status_code == 200
                mf_data = masked_fx_resp.json()["data"]
                assert "FOLIO_MISMATCH" not in mf_data["counts_by_scope"]
                assert "MISSING_IN_EXTERNAL" not in mf_data["counts_by_scope"]
                cb_rec = next(
                    r
                    for r in mf_data["records"]
                    if r["reconciliation_scope"] == "COST_BASIS"
                )
                assert cb_rec["folio_verification_status"] == "UNVERIFIED"
                assert cb_rec["fx_status"] == "MISSING_FX"
                assert cb_rec["status"] == "DISCREPANCY_OPEN"
                assert cb_rec["ledger_value"] is None

                # 9. Verify ledger & tax-lot immutability and audit event PII safety
                async with factory() as s:
                    after_snap = await _protected_ledger_snapshot(s)
                    assert after_snap == before_8b_snap

                    audits = (
                        await s.execute(
                            select(AuditEvent).where(
                                AuditEvent.event_type == "cas_reconciliation_completed",
                                AuditEvent.resource_id == imp_id,
                            )
                        )
                    ).scalars().all()
                    assert len(audits) >= 1
                    assert "91029384/12" not in repr(audits[0].action_metadata)
                    assert audits[0].action_metadata["statement_date"] == "2025-01-31"
