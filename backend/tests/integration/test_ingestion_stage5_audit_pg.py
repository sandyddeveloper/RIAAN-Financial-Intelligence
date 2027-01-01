"""Stage 5 Integration, Security, Concurrency, and Cross-Milestone Audit Tests (PostgreSQL 18)."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from app.core.logging import REDACTED, redact_text
from app.core.security import create_access_token, hash_password
from app.db.models.accounting import (
    Account,
    AssetCategory,
    FinancialInstrument,
    InstrumentIdentifier,
    Portfolio,
    ReconciliationRecord,
)
from app.db.models.connections import BrokerConnection
from app.db.models.user import AuthSession, User
from app.main import create_app
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import TEST_JWT_SECRET, make_test_settings

pytestmark = pytest.mark.integration

_PREFIX = "/api/v1"


async def _seed_stage5_context(
    engine: AsyncEngine,
) -> tuple[dict[str, str], dict[str, str], dict[str, str], UUID, UUID, UUID, UUID, str, str]:
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    owner_id, viewer_id, other_id = uuid4(), uuid4(), uuid4()
    owner_sess, viewer_sess, other_sess = uuid4(), uuid4(), uuid4()

    async with factory() as s:
        s.add_all(
            [
                User(
                    id=owner_id,
                    email=f"s5-owner-{owner_id.hex[:8]}@riaan.local",
                    password_hash=hash_password("Stage5OwnerPass!9"),
                    display_name="S5 Owner",
                    role="owner",
                ),
                User(
                    id=viewer_id,
                    email=f"s5-viewer-{viewer_id.hex[:8]}@riaan.local",
                    password_hash=hash_password("Stage5ViewerPass!9"),
                    display_name="S5 Viewer",
                    role="viewer",
                ),
                User(
                    id=other_id,
                    email=f"s5-other-{other_id.hex[:8]}@riaan.local",
                    password_hash=hash_password("Stage5OtherPass!9"),
                    display_name="S5 Other",
                    role="owner",
                ),
            ]
        )
        await s.flush()
        s.add_all(
            [
                AuthSession(
                    id=owner_sess,
                    user_id=owner_id,
                    refresh_token_hash="r_s5_o_" + owner_id.hex,
                    expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
                ),
                AuthSession(
                    id=viewer_sess,
                    user_id=viewer_id,
                    refresh_token_hash="r_s5_v_" + viewer_id.hex,
                    expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
                ),
                AuthSession(
                    id=other_sess,
                    user_id=other_id,
                    refresh_token_hash="r_s5_x_" + other_id.hex,
                    expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
                ),
            ]
        )
        p = Portfolio(
            user_id=owner_id,
            name="Stage 5 Audit Portfolio",
            base_currency="INR",
            is_default=True,
        )
        s.add(p)
        await s.flush()

        a = Account(
            user_id=owner_id,
            portfolio_id=p.id,
            label="Zerodha S5",
            account_type="demat_equity",
            institution_name="Zerodha",
            base_currency="INR",
            metadata_json={"folio": "S5FOL001"},
        )
        s.add(a)

        cat = AssetCategory(
            code=f"IN_EQ_S5_{owner_id.hex[:6]}",
            name="Indian Equity S5",
            asset_group="equity",
            default_allows_fractional=False,
            default_quantity_scale=0,
            default_valuation_basis="market_close",
            default_stale_hours=24,
        )
        s.add(cat)
        await s.flush()

        inst = FinancialInstrument(
            category_id=cat.id,
            canonical_symbol=f"TCS_{owner_id.hex[:6]}",
            name="Tata Consultancy Services",
            exchange_code="NSE",
            currency="INR",
            allows_fractional=False,
            quantity_scale=0,
            valuation_basis="market_close",
        )
        s.add(inst)
        await s.flush()

        isin = f"INE{owner_id.hex[:9].upper()}"
        s.add(
            InstrumentIdentifier(
                instrument_id=inst.id,
                id_type="isin",
                id_value=isin,
                effective_from=date(2000, 1, 1),
                is_primary=True,
            )
        )

        # Seed a BrokerConnection with encrypted secret_ref to audit non-leakage.
        prov_code = "nse_bhavcopy"
        s.add(
            BrokerConnection(
                user_id=owner_id,
                broker_code="zerodha",
                label="Zerodha ReadOnly",
                access_mode="read_only",
                status="active",
                secret_ref_encrypted="enc_broker_creds_should_never_leak",
            )
        )
        await s.commit()

    owner_tok, _ = create_access_token(
        user_id=owner_id, session_id=owner_sess, role="owner", secret_key=TEST_JWT_SECRET
    )
    viewer_tok, _ = create_access_token(
        user_id=viewer_id, session_id=viewer_sess, role="viewer", secret_key=TEST_JWT_SECRET
    )
    other_tok, _ = create_access_token(
        user_id=other_id, session_id=other_sess, role="owner", secret_key=TEST_JWT_SECRET
    )
    return (
        {"Authorization": f"Bearer {owner_tok}"},
        {"Authorization": f"Bearer {viewer_tok}"},
        {"Authorization": f"Bearer {other_tok}"},
        owner_id,
        p.id,
        a.id,
        inst.id,
        isin,
        prov_code,
    )


async def test_stage5_e2e_ingestion_valuation_security_concurrency_and_legacy_audit_pg(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    owner_hdr, viewer_hdr, other_hdr, owner_id, pid, aid, inst_id, isin, prov_code = (
        await _seed_stage5_context(db_engine)
    )
    settings = make_test_settings(vault_dir=str(tmp_path / "vault_s5"))
    app = create_app(settings=settings)

    # 1. Sensitive-header redaction audit (X-PDF-Password must be scrubbed in logs).
    redacted_msg = redact_text("X-PDF-Password: SuperSecretPDF99! password=AnotherSecret")
    assert "SuperSecretPDF99!" not in redacted_msg
    assert "AnotherSecret" not in redacted_msg
    assert REDACTED in redacted_msg

    csv_payload = (
        "date,type,isin,quantity,price,amount,order_id\n"
        "2026-12-01,Deposit,,,0,50000.00,S5-DEP-1\n"
        f"2026-12-05,Buy,{isin},5,3000.00,,S5-BUY-1\n"
    ).encode("utf-8")

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # 2. Read-only provider & broker connection audit: no credential leakage.
            provs = await client.get(f"{_PREFIX}/data-providers", headers=owner_hdr)
            assert provs.status_code == 200
            assert all(p["is_read_only"] is True for p in provs.json()["data"])
            conns = await client.get(f"{_PREFIX}/broker-connections", headers=owner_hdr)
            assert conns.status_code == 200
            assert "enc_broker_creds_should_never_leak" not in conns.text
            assert "secret_ref_encrypted" not in conns.text

            # 3. Concurrent duplicate raw upload -> one batch, no duplicate rows.
            up_results = await asyncio.gather(
                client.post(
                    f"{_PREFIX}/portfolios/{pid}/imports",
                    headers={**owner_hdr, "Content-Type": "text/csv"},
                    params={
                        "source_type": "groww_csv",
                        "original_filename": "s5_concurrent.csv",
                        "account_id": str(aid),
                    },
                    content=csv_payload,
                ),
                client.post(
                    f"{_PREFIX}/portfolios/{pid}/imports",
                    headers={**owner_hdr, "Content-Type": "text/csv"},
                    params={
                        "source_type": "groww_csv",
                        "original_filename": "s5_concurrent.csv",
                        "account_id": str(aid),
                    },
                    content=csv_payload,
                ),
            )
            statuses = sorted(r.status_code for r in up_results)
            assert statuses in ([200, 201], [201, 201])
            imp_ids = {r.json()["data"]["id"] for r in up_results}
            assert len(imp_ids) == 1
            imp_id = next(iter(imp_ids))

            # 4. Security matrix: 401 unauthenticated, 403 viewer on writes, 404 foreign owner.
            assert (await client.get(f"{_PREFIX}/portfolios/{pid}/imports")).status_code == 401
            assert (
                await client.post(
                    f"{_PREFIX}/portfolios/{pid}/imports/{imp_id}/parse", headers=viewer_hdr
                )
            ).status_code == 403
            assert (
                await client.post(f"{_PREFIX}/vault/cleanup-orphans", headers=viewer_hdr)
            ).status_code == 403
            assert (
                await client.get(f"{_PREFIX}/portfolios/{pid}/imports/{imp_id}", headers=other_hdr)
            ).status_code == 404

            # 5. Parse -> Commit -> Reconcile (concurrent) -> Market Valuation & Return Metrics.
            parse_r = await client.post(
                f"{_PREFIX}/portfolios/{pid}/imports/{imp_id}/parse", headers=owner_hdr
            )
            assert parse_r.status_code == 200
            assert parse_r.json()["data"]["valid_rows"] == 2

            commit_r = await client.post(
                f"{_PREFIX}/portfolios/{pid}/imports/{imp_id}/commit",
                headers=owner_hdr,
                json={"decisions": []},
            )
            assert commit_r.status_code == 200
            assert commit_r.json()["data"]["committed_rows"] == 2

            recon_payload = {
                "items": [
                    {
                        "reconciliation_scope": "HOLDING_QTY",
                        "source_side": "broker_statement",
                        "statement_date": "2026-12-31",
                        "external_value": "5",
                        "account_id": str(aid),
                        "import_id": imp_id,
                        "instrument_id": str(inst_id),
                        "unit_or_currency": "SHARES",
                    },
                    {
                        "reconciliation_scope": "CASH_BALANCE",
                        "source_side": "broker_statement",
                        "statement_date": "2026-12-31",
                        "external_value": "35000.00",
                        "account_id": str(aid),
                        "import_id": imp_id,
                        "unit_or_currency": "INR",
                    },
                ]
            }
            recon_pair = await asyncio.gather(
                client.post(
                    f"{_PREFIX}/portfolios/{pid}/reconciliation/run",
                    headers=owner_hdr,
                    json=recon_payload,
                ),
                client.post(
                    f"{_PREFIX}/portfolios/{pid}/reconciliation/run",
                    headers=owner_hdr,
                    json=recon_payload,
                ),
            )
            assert all(r.status_code == 200 for r in recon_pair)
            assert all(row["status"] == "MATCHED" for row in recon_pair[0].json()["data"])

            # Cross-milestone regression: ingest market price and compute portfolio valuation.
            price_r = await client.post(
                f"{_PREFIX}/market-data/prices",
                headers=owner_hdr,
                json={
                    "instrument_id": str(inst_id),
                    "provider_code": prov_code,
                    "price_date": "2026-12-31",
                    "price_timestamp": "2026-12-31T16:00:00Z",
                    "price_type": "EOD_CLOSE",
                    "close_price": "3200.00",
                    "currency": "INR",
                },
            )
            assert price_r.status_code == 200

            val_r = await client.post(
                f"{_PREFIX}/portfolios/{pid}/valuations/compute",
                headers=owner_hdr,
                json={"valuation_date": "2026-12-31"},
            )
            assert val_r.status_code == 200
            val_data = val_r.json()["data"]
            # 5 shares * 3200 = 16000 holdings + 35000 cash = 51000 total_market_value
            assert Decimal(val_data["valued_market_value"]) == Decimal("16000.00")
            assert Decimal(val_data["cash_value"]) == Decimal("35000.00")
            assert Decimal(val_data["total_market_value"]) == Decimal("51000.00")
            assert val_data["completeness_status"] == "COMPLETE"

            # 6. Legacy-backfilled ReconciliationRecord compatibility & immutable resolution.
            factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
            legacy_id = uuid4()
            async with factory() as s:
                s.add(
                    ReconciliationRecord(
                        id=legacy_id,
                        user_id=owner_id,
                        portfolio_id=pid,
                        account_id=aid,
                        run_id=legacy_id,
                        statement_date=date(2025, 3, 31),
                        as_of_date=date(2025, 3, 31),
                        reconciliation_scope="CASH_BALANCE",
                        source_side="manual_check",
                        tolerance_policy_version="v1",
                        run_key_sha256="a" * 64,
                        is_legacy_backfill=True,
                        ledger_value=Decimal("1000.000000000000"),
                        external_value=Decimal("1010.000000000000"),
                        difference=Decimal("10.000000000000"),
                        tolerance_used=Decimal("0.000000000000"),
                        unit_or_currency="INR",
                        status="DISCREPANCY_OPEN",
                    )
                )
                await s.commit()

            list_legacy = await client.get(
                f"{_PREFIX}/portfolios/{pid}/reconciliation/records",
                headers=owner_hdr,
                params={"status": "DISCREPANCY_OPEN"},
            )
            assert list_legacy.status_code == 200
            legacy_rows = [r for r in list_legacy.json()["data"] if r["id"] == str(legacy_id)]
            assert len(legacy_rows) == 1
            assert legacy_rows[0]["is_legacy_backfill"] is True

            resolve_legacy = await client.post(
                f"{_PREFIX}/portfolios/{pid}/reconciliation/records/{legacy_id}/resolve",
                headers=owner_hdr,
                json={
                    "resolution_status": "ACCEPTED_VARIANCE",
                    "resolution_notes": "Legacy pre-migration variance accepted",
                },
            )
            assert resolve_legacy.status_code == 200
            assert resolve_legacy.json()["data"]["status"] == "ACCEPTED_VARIANCE"

            # Verify DB has exactly 2 recon records for 2026-12-31 (concurrent run did not duplicate).
            async with factory() as s:
                rows = (
                    await s.execute(
                        select(ReconciliationRecord).where(
                            ReconciliationRecord.portfolio_id == pid,
                            ReconciliationRecord.statement_date == date(2026, 12, 31),
                        )
                    )
                ).scalars().all()
                assert len(rows) == 2
