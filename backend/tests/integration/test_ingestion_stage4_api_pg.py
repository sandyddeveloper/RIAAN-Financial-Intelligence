"""PostgreSQL 18 integration tests for Stage 4 Review, Resolution, and Ingestion APIs."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from app.core.security import create_access_token, hash_password
from app.db.models.accounting import (
    Account,
    AssetCategory,
    FinancialInstrument,
    InstrumentIdentifier,
    Portfolio,
)
from app.db.models.user import AuthSession, User
from app.main import create_app
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import TEST_JWT_SECRET, make_test_settings

pytestmark = pytest.mark.integration

_PREFIX = "/api/v1"


async def _seed_stage4_api_context(
    engine: AsyncEngine,
) -> tuple[dict[str, str], dict[str, str], dict[str, str], UUID, UUID, UUID, str]:
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    owner_id, viewer_id, other_id = uuid4(), uuid4(), uuid4()
    owner_sess, viewer_sess, other_sess = uuid4(), uuid4(), uuid4()

    async with factory() as s:
        s.add_all(
            [
                User(
                    id=owner_id,
                    email=f"s4-owner-{owner_id.hex[:8]}@riaan.local",
                    password_hash=hash_password("Stage4OwnerPass!9"),
                    display_name="S4 Owner",
                    role="owner",
                ),
                User(
                    id=viewer_id,
                    email=f"s4-viewer-{viewer_id.hex[:8]}@riaan.local",
                    password_hash=hash_password("Stage4ViewerPass!9"),
                    display_name="S4 Viewer",
                    role="viewer",
                ),
                User(
                    id=other_id,
                    email=f"s4-other-{other_id.hex[:8]}@riaan.local",
                    password_hash=hash_password("Stage4OtherPass!9"),
                    display_name="S4 Other",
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
                    refresh_token_hash="r_s4_o_" + owner_id.hex,
                    expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
                ),
                AuthSession(
                    id=viewer_sess,
                    user_id=viewer_id,
                    refresh_token_hash="r_s4_v_" + viewer_id.hex,
                    expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
                ),
                AuthSession(
                    id=other_sess,
                    user_id=other_id,
                    refresh_token_hash="r_s4_x_" + other_id.hex,
                    expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
                ),
            ]
        )
        p = Portfolio(
            user_id=owner_id,
            name="Stage 4 API Portfolio",
            base_currency="INR",
            is_default=True,
        )
        s.add(p)
        await s.flush()

        a = Account(
            user_id=owner_id,
            portfolio_id=p.id,
            label="Groww S4",
            account_type="demat_equity",
            institution_name="Groww",
            base_currency="INR",
        )
        s.add(a)

        cat = AssetCategory(
            code=f"IN_EQ_S4_{owner_id.hex[:6]}",
            name="Indian Equity S4",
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
            canonical_symbol=f"INFY_{owner_id.hex[:6]}",
            name="Infosys Ltd",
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
        p.id,
        a.id,
        inst.id,
        isin,
    )


async def test_stage4_review_resolution_and_security_apis_pg(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    owner_hdr, viewer_hdr, other_hdr, pid, aid, inst_id, isin = (
        await _seed_stage4_api_context(db_engine)
    )
    settings = make_test_settings(vault_dir=str(tmp_path / "vault"))
    app = create_app(settings=settings)

    csv_payload = (
        "date,type,isin,quantity,price,amount,order_id\n"
        "2026-12-01,Deposit,,,0,25000.00,S4-DEP-1\n"
        f"2026-12-10,Buy,{isin},4,1500.00,,S4-BUY-1\n"
    ).encode("utf-8")

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # 1. Raw upload -> list imports -> parse -> list records -> commit -> idempotent replay
            up = await client.post(
                f"{_PREFIX}/portfolios/{pid}/imports",
                headers={**owner_hdr, "Content-Type": "text/csv"},
                params={
                    "source_type": "groww_csv",
                    "original_filename": "s4_flow.csv",
                    "account_id": str(aid),
                },
                content=csv_payload,
            )
            assert up.status_code == 201
            imp_id = up.json()["data"]["id"]

            listed = await client.get(f"{_PREFIX}/portfolios/{pid}/imports", headers=owner_hdr)
            assert listed.status_code == 200
            assert len(listed.json()["data"]) == 1

            # Viewer cannot trigger parse/commit (403); unauthenticated gets 401; other owner gets 404.
            assert (
                await client.post(
                    f"{_PREFIX}/portfolios/{pid}/imports/{imp_id}/parse", headers=viewer_hdr
                )
            ).status_code == 403
            assert (
                await client.post(f"{_PREFIX}/portfolios/{pid}/imports/{imp_id}/parse")
            ).status_code == 401
            assert (
                await client.post(
                    f"{_PREFIX}/portfolios/{pid}/imports/{imp_id}/parse", headers=other_hdr
                )
            ).status_code == 404

            parsed = await client.post(
                f"{_PREFIX}/portfolios/{pid}/imports/{imp_id}/parse", headers=owner_hdr
            )
            assert parsed.status_code == 200
            assert parsed.json()["data"]["status"] == "VALIDATED"
            assert parsed.json()["data"]["valid_rows"] == 2

            recs = await client.get(
                f"{_PREFIX}/portfolios/{pid}/imports/{imp_id}/records", headers=owner_hdr
            )
            assert recs.status_code == 200
            assert len(recs.json()["data"]) == 2
            assert "raw_payload_encrypted" not in recs.json()["data"][0]

            committed = await client.post(
                f"{_PREFIX}/portfolios/{pid}/imports/{imp_id}/commit",
                headers=owner_hdr,
                json={"decisions": []},
            )
            assert committed.status_code == 200
            assert committed.json()["data"]["status"] == "COMMITTED"
            assert committed.json()["data"]["committed_rows"] == 2

            replay = await client.post(
                f"{_PREFIX}/portfolios/{pid}/imports/{imp_id}/commit",
                headers=owner_hdr,
                json={"decisions": []},
            )
            assert replay.status_code == 200
            assert replay.json()["data"]["idempotent_replay"] is True

            # 2. Near-duplicate import -> flagged DUPLICATE_SUSPECTED -> skip decision -> immutable
            csv_dup = (
                "date,type,isin,quantity,price,order_id\n"
                f"2026-12-11,Buy,{isin},4,1500.00,S4-BUY-NEAR\n"
            ).encode("utf-8")
            up_dup = await client.post(
                f"{_PREFIX}/portfolios/{pid}/imports",
                headers={**owner_hdr, "Content-Type": "text/csv"},
                params={
                    "source_type": "groww_csv",
                    "original_filename": "s4_dup.csv",
                    "account_id": str(aid),
                },
                content=csv_dup,
            )
            dup_imp_id = up_dup.json()["data"]["id"]
            await client.post(
                f"{_PREFIX}/portfolios/{pid}/imports/{dup_imp_id}/parse", headers=owner_hdr
            )
            dup_recs = (
                await client.get(
                    f"{_PREFIX}/portfolios/{pid}/imports/{dup_imp_id}/records",
                    headers=owner_hdr,
                )
            ).json()["data"]
            assert dup_recs[0]["status"] == "DUPLICATE_SUSPECTED"
            dup_rec_id = dup_recs[0]["id"]

            skip_res = await client.post(
                f"{_PREFIX}/portfolios/{pid}/imports/{dup_imp_id}/commit",
                headers=owner_hdr,
                json={
                    "decisions": [
                        {
                            "import_record_id": dup_rec_id,
                            "action": "skip",
                            "reason": "Already captured via S4-BUY-1",
                        }
                    ]
                },
            )
            assert skip_res.status_code == 200
            assert skip_res.json()["data"]["status"] == "COMMITTED"
            assert skip_res.json()["data"]["committed_rows"] == 0

            # 3. Reconciliation run -> list -> resolve -> 409 on re-resolve
            recon_run = await client.post(
                f"{_PREFIX}/portfolios/{pid}/reconciliation/run",
                headers=owner_hdr,
                json={
                    "items": [
                        {
                            "reconciliation_scope": "HOLDING_QTY",
                            "source_side": "broker_statement",
                            "statement_date": "2026-12-31",
                            "external_value": "4",
                            "account_id": str(aid),
                            "instrument_id": str(inst_id),
                            "unit_or_currency": "SHARES",
                        },
                        {
                            "reconciliation_scope": "CASH_BALANCE",
                            "source_side": "cas_cams",
                            "statement_date": "2026-12-31",
                            "external_value": "19050.00",
                            "account_id": str(aid),
                            "unit_or_currency": "INR",
                        },
                    ]
                },
            )
            assert recon_run.status_code == 200
            recon_rows = recon_run.json()["data"]
            assert recon_rows[0]["status"] == "MATCHED"
            assert recon_rows[1]["status"] == "DISCREPANCY_OPEN"
            assert isinstance(recon_rows[1]["ledger_value"], str)
            disc_id = recon_rows[1]["id"]

            listed_recon = await client.get(
                f"{_PREFIX}/portfolios/{pid}/reconciliation/records",
                headers=owner_hdr,
                params={"status": "DISCREPANCY_OPEN"},
            )
            assert listed_recon.status_code == 200
            assert len(listed_recon.json()["data"]) == 1
            assert listed_recon.json()["data"][0]["is_legacy_backfill"] is False

            # Viewer cannot resolve (403)
            assert (
                await client.post(
                    f"{_PREFIX}/portfolios/{pid}/reconciliation/records/{disc_id}/resolve",
                    headers=viewer_hdr,
                    json={
                        "resolution_status": "ACCEPTED_VARIANCE",
                        "resolution_notes": "Viewer should be forbidden",
                    },
                )
            ).status_code == 403

            resolved = await client.post(
                f"{_PREFIX}/portfolios/{pid}/reconciliation/records/{disc_id}/resolve",
                headers=owner_hdr,
                json={
                    "resolution_status": "ACCEPTED_VARIANCE",
                    "resolution_notes": "Verified timing difference of 50 INR",
                },
            )
            assert resolved.status_code == 200
            assert resolved.json()["data"]["status"] == "ACCEPTED_VARIANCE"

            # Re-resolving must fail with 409 Conflict
            re_resolve = await client.post(
                f"{_PREFIX}/portfolios/{pid}/reconciliation/records/{disc_id}/resolve",
                headers=owner_hdr,
                json={
                    "resolution_status": "ACCEPTED_VARIANCE",
                    "resolution_notes": "Cannot overwrite",
                },
            )
            assert re_resolve.status_code == 409
