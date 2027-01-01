"""PostgreSQL 18 integration tests for Stage A6.1 CAS PDF parsing, password retry, and normalization."""

from __future__ import annotations

import io
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from app.core.security import create_access_token, hash_password
from app.db.models.accounting import (
    Account,
    AssetCategory,
    ExternalImport,
    FinancialInstrument,
    ImportRecord,
    InstrumentIdentifier,
    Portfolio,
    Transaction,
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


def _make_synthetic_pdf(pages_lines: list[list[str]], *, password: str | None = None) -> bytes:
    writer = PdfWriter()
    font_dict = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font_dict)

    for lines in pages_lines:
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


async def _seed_cas_context(engine: AsyncEngine) -> dict[str, object]:
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    owner_id = uuid4()
    sess_id = uuid4()
    port_id = uuid4()
    acct_id = uuid4()
    cat_id = uuid4()
    inst_id = uuid4()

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
            s.add(
                User(
                    id=owner_id,
                    email="cas_owner@riaan.local",
                    display_name="CAS Owner",
                    password_hash=hash_password("StrongPass123!"),
                    role="owner",
                    is_active=True,
                )
            )
            await s.flush()
            s.add(
                AuthSession(
                    id=sess_id,
                    user_id=owner_id,
                    refresh_token_hash="hash_cas_owner",
                    expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
                )
            )
            s.add(
                Portfolio(
                    id=port_id,
                    user_id=owner_id,
                    name="CAS MF Portfolio",
                    base_currency="INR",
                )
            )
            await s.flush()
            s.add(
                Account(
                    id=acct_id,
                    user_id=owner_id,
                    portfolio_id=port_id,
                    label="CAMS MF Folio",
                    account_type="mf_folio",
                    institution_name="CAMS",
                    base_currency="INR",
                )
            )
            cat_row = (
                await s.execute(
                    select(AssetCategory).where(AssetCategory.code == "IN_MUTUAL_FUND")
                )
            ).scalar_one()
            cat_id = cat_row.id
            s.add(
                FinancialInstrument(
                    id=inst_id,
                    category_id=cat_id,
                    canonical_symbol="INF209K01157",
                    name="Nifty 50 Index Fund",
                    exchange_code="AMFI",
                    currency="INR",
                    allows_fractional=True,
                    quantity_scale=4,
                    valuation_basis="nav_eod",
                    allows_short=False,
                    is_active=True,
                )
            )
            await s.flush()
            s.add(
                InstrumentIdentifier(
                    instrument_id=inst_id,
                    id_type="isin",
                    id_value="INF209K01157",
                    is_primary=True,
                )
            )

    tok, _ = create_access_token(
        user_id=owner_id,
        session_id=sess_id,
        role="owner",
        secret_key=TEST_JWT_SECRET,
    )
    return {
        "owner_id": owner_id,
        "portfolio_id": port_id,
        "account_id": acct_id,
        "instrument_id": inst_id,
        "headers": {"Authorization": f"Bearer {tok}"},
    }


async def test_a61_cas_pdf_password_retry_normalization_and_selective_commit_pg(
    db_engine: AsyncEngine,
) -> None:
    ctx = await _seed_cas_context(db_engine)
    port_id: UUID = ctx["portfolio_id"]  # type: ignore[assignment]
    acct_id: UUID = ctx["account_id"]  # type: ignore[assignment]
    inst_id: UUID = ctx["instrument_id"]  # type: ignore[assignment]
    auth_headers: dict[str, str] = ctx["headers"]  # type: ignore[assignment]

    pdf_secret = "CAMS_SECRET_PAN1234"
    wrong_secret = "WRONG_SECRET_9999"
    cas_pdf = _make_synthetic_pdf(
        [
            [
                "CAMS Consolidated Account Statement",
                "01-Jan-2025 to 31-Jan-2025",
                "PAN: ABCDE1234F Email: cas@example.com Mobile: +91 9876543210",
                "Folio No: 91029384/12",
                "Nifty 50 Index Fund - ISIN: INF209K01157 AMFI: 120716",
                "05-Jan-2025 | SIP Purchase | 10,000.00 | 100.000 | 100.0000",
                "10-Jan-2025 | Stamp Duty | 0.50 | 0.000 | 1.0000",
                "15-Jan-2025 | IDCW Payout | 250.00 | 0.000 | 1.0000",
                "20-Jan-2025 | IDCW Reinvest | 500.00 | 5.000 | 100.0000",
                "25-Jan-2025 | Bonus Units | 0.00 | 10.000 | 0.0000",
                "Closing Unit Balance: 115.000",
                "Total Cost Value: 10,500.50",
                "Market Value on 31-Jan-2025: 12,075.00",
            ]
        ],
        password=pdf_secret,
    )

    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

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
                # 1. Deposit INR cash so BUY/TAX commits succeed cleanly
                dep_resp = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/transactions",
                    headers=auth_headers,
                    json={
                        "account_id": str(acct_id),
                        "txn_type": "DEPOSIT",
                        "trade_date": "2025-01-01",
                        "settlement_date": "2025-01-01",
                        "settlement_status": "CONFIRMED",
                        "effective_at": "2025-01-01T09:00:00Z",
                        "currency": "INR",
                        "fx_rate_to_base": "1",
                        "gross_amount": "50000.00",
                        "net_amount": "50000.00",
                        "is_external_cash_flow": True,
                        "idempotency_key": "a61-dep-1",
                        "legs": [
                            {"entry_account_type": "CASH", "direction": "DEBIT", "amount": "50000.00", "currency": "INR"},
                            {"entry_account_type": "EXTERNAL_CAPITAL", "direction": "CREDIT", "amount": "50000.00", "currency": "INR"},
                        ],
                    },
                )
                assert dep_resp.status_code == 201

                # 1b. Upload with X-PDF-Password header must be rejected (422) and stage nothing
                rej_up = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports",
                    params={
                        "source_type": "cas_cams",
                        "original_filename": "rejected_pw_upload.pdf",
                        "account_id": str(acct_id),
                    },
                    headers={
                        **auth_headers,
                        "content-type": "application/pdf",
                        "X-PDF-Password": pdf_secret,
                    },
                    content=cas_pdf,
                )
                assert rej_up.status_code == 422
                async with factory() as s:
                    staged_rows = (
                        await s.execute(
                            select(ExternalImport).where(ExternalImport.portfolio_id == port_id)
                        )
                    ).scalars().all()
                    assert len(staged_rows) == 0

                # 2. Upload encrypted CAMS CAS PDF
                up_resp = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports",
                    params={
                        "source_type": "cas_cams",
                        "original_filename": "cams_jan2025.pdf",
                        "account_id": str(acct_id),
                    },
                    headers={**auth_headers, "content-type": "application/pdf"},
                    content=cas_pdf,
                )
                assert up_resp.status_code == 201
                import_id = up_resp.json()["data"]["id"]
                assert up_resp.json()["data"]["status"] == "UPLOADED"

                # 3. Parse without password -> 422, remains UPLOADED, 0 ImportRecords
                no_pw_resp = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{import_id}/parse",
                    headers=auth_headers,
                )
                assert no_pw_resp.status_code == 422
                assert no_pw_resp.json()["error"]["code"] == "PDF_PASSWORD_ERROR"

                # 4. Parse with wrong password -> 422, remains UPLOADED, 0 ImportRecords
                bad_pw_resp = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{import_id}/parse",
                    headers={**auth_headers, "X-PDF-Password": wrong_secret},
                )
                assert bad_pw_resp.status_code == 422
                assert bad_pw_resp.json()["error"]["code"] == "PDF_PASSWORD_ERROR"

                async with factory() as s:
                    imp_row = await s.get(ExternalImport, UUID(import_id))
                    assert imp_row is not None
                    assert imp_row.status == "UPLOADED"
                    rec_count = (
                        await s.execute(
                            select(ImportRecord).where(ImportRecord.import_id == UUID(import_id))
                        )
                    ).scalars().all()
                    assert len(rec_count) == 0
                    audits = (
                        await s.execute(
                            select(AuditEvent).where(
                                AuditEvent.resource_id == import_id,
                                AuditEvent.event_type == "import_parse_failed",
                            )
                        )
                    ).scalars().all()
                    assert len(audits) == 2
                    for a in audits:
                        assert a.action_metadata.get("failure_category") == "PDF_PASSWORD_ERROR"
                        assert wrong_secret not in repr(a.action_metadata)

                # 5. Non-CAS CSV import rejects X-PDF-Password on /parse
                csv_up = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports",
                    params={
                        "source_type": "generic_csv",
                        "original_filename": "sample.csv",
                        "account_id": str(acct_id),
                    },
                    headers={**auth_headers, "content-type": "text/csv"},
                    content=b"trade_date,txn_type,currency,net_amount\n2025-01-02,DEPOSIT,INR,100.00\n",
                )
                assert csv_up.status_code == 201
                csv_id = csv_up.json()["data"]["id"]
                csv_pw_resp = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{csv_id}/parse",
                    headers={**auth_headers, "X-PDF-Password": "some-password"},
                )
                assert csv_pw_resp.status_code == 422

                # 6. Retry /parse on CAS PDF with correct password -> VALIDATED
                ok_parse = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{import_id}/parse",
                    headers={**auth_headers, "X-PDF-Password": pdf_secret},
                )
                assert ok_parse.status_code == 200
                parsed_data = ok_parse.json()["data"]
                assert parsed_data["status"] == "VALIDATED"
                assert parsed_data["parser_version"] == "cas_cams_v1"
                assert parsed_data["total_rows"] == 6
                assert parsed_data["valid_rows"] == 6

                recs_resp = await client.get(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{import_id}/records",
                    headers=auth_headers,
                )
                assert recs_resp.status_code == 200
                recs = recs_resp.json()["data"]
                assert len(recs) == 6
                for r in recs:
                    assert pdf_secret not in repr(r)
                    assert "ABCDE1234F" not in repr(r)
                    assert "cas@example.com" not in repr(r)
                    assert "9876543210" not in repr(r)

                snap_rec = next(r for r in recs if r["record_kind"] == "holding_snapshot")
                assert snap_rec["normalized_json"]["statement_date"] == "2025-01-31"
                assert snap_rec["normalized_json"]["folio_number"] == "****4/12"
                assert snap_rec["normalized_json"]["instrument_id"] == str(inst_id)
                assert snap_rec["normalized_json"]["closing_units"] == "115.000000000000"

                # 7. Selective commit -> commits transaction & dividend rows with txn_subtype;
                #    holding_snapshot & corporate_action remain non-committed.
                commit_resp = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{import_id}/commit",
                    headers=auth_headers,
                    json={"decisions": []},
                )
                assert commit_resp.status_code == 200, commit_resp.text
                assert commit_resp.json()["data"]["committed_rows"] == 3

                async with factory() as s:
                    txns = list(
                        (
                            await s.execute(
                                select(Transaction).where(Transaction.import_id == UUID(import_id))
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert len(txns) == 3
                    assert {t.txn_subtype for t in txns} == {"sip", "stamp_duty", "idcw_payout"}

                    non_committable = list(
                        (
                            await s.execute(
                                select(ImportRecord).where(
                                    ImportRecord.import_id == UUID(import_id),
                                    ImportRecord.record_kind.in_(
                                        ["holding_snapshot", "corporate_action"]
                                    ),
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert len(non_committable) == 3
                    assert all(r.posted_txn_id is None for r in non_committable)

                # 8. Corrupted PDF -> terminal FAILED status on /parse
                bad_up = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports",
                    params={
                        "source_type": "cas_cams",
                        "original_filename": "corrupt.pdf",
                        "account_id": str(acct_id),
                    },
                    headers={**auth_headers, "content-type": "application/pdf"},
                    content=b"%PDF-1.4\n%%corrupt-payload-not-a-valid-xref",
                )
                assert bad_up.status_code == 201
                bad_id = bad_up.json()["data"]["id"]
                bad_parse = await client.post(
                    f"{_PREFIX}/portfolios/{port_id}/imports/{bad_id}/parse",
                    headers=auth_headers,
                )
                assert bad_parse.status_code == 422

                async with factory() as s:
                    bad_row = await s.get(ExternalImport, UUID(bad_id))
                    assert bad_row is not None
                    assert bad_row.status == "FAILED"
                    assert bad_row.error_summary is not None
