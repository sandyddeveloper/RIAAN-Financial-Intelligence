"""Stage 5 Integration, Security, Concurrency, and Cross-Milestone Audit Tests (PostgreSQL 18)."""

from __future__ import annotations

import asyncio
import io
import logging
import tempfile
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from app.accounting.repositories.ingestion import IngestionRepository
from app.core.logging import REDACTED, RedactingJsonFormatter
from app.core.security import create_access_token, hash_password
from app.db.models.accounting import (
    Account,
    AssetCategory,
    ExternalImport,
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

        # Use seeded nse_bhavcopy provider and seed a BrokerConnection with encrypted secret_ref.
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


def _assert_no_plaintext_on_disk(directory: Path, sentinel: bytes) -> None:
    for path in directory.rglob("*"):
        if path.is_file():
            assert sentinel not in path.read_bytes(), f"Plaintext sentinel leaked in {path}"


async def test_stage5_e2e_ingestion_valuation_returns_security_and_legacy_audit_pg(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    owner_hdr, viewer_hdr, other_hdr, owner_id, pid, aid, inst_id, isin, prov_code = (
        await _seed_stage5_context(db_engine)
    )
    vault_dir = tmp_path / "vault_s5"
    settings = make_test_settings(vault_dir=str(vault_dir))
    app = create_app(settings=settings)

    # Capture application-controlled logs through RedactingJsonFormatter.
    # Note: External reverse-proxy / telemetry header redaction is an infrastructure concern.
    log_stream = io.StringIO()
    log_handler = logging.StreamHandler(log_stream)
    log_handler.setFormatter(RedactingJsonFormatter())
    riaan_logger = logging.getLogger("riaan")
    app_logger = logging.getLogger("app")
    riaan_logger.addHandler(log_handler)
    app_logger.addHandler(log_handler)

    plaintext_sentinel = b"S5_PLAINTEXT_SENTINEL_998877"
    pdf_secret = "RealRequestPdfSecret!42"
    csv_payload = (
        "date,type,isin,quantity,price,amount,order_id\n"
        f"2026-12-01,Deposit,,,0,50000.00,{plaintext_sentinel.decode()}\n"
        f"2026-12-05,Buy,{isin},5,3000.00,,S5-BUY-1\n"
    ).encode("utf-8")

    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://testserver",
            ) as client:
                # 1. Read-only provider & broker connection audit: no credential leakage.
                provs = await client.get(f"{_PREFIX}/data-providers", headers=owner_hdr)
                assert provs.status_code == 200
                assert all(p["is_read_only"] is True for p in provs.json()["data"])
                conns = await client.get(f"{_PREFIX}/broker-connections", headers=owner_hdr)
                assert conns.status_code == 200
                assert "enc_broker_creds_should_never_leak" not in conns.text
                assert "secret_ref_encrypted" not in conns.text
                other_conns = await client.get(f"{_PREFIX}/broker-connections", headers=other_hdr)
                assert other_conns.status_code == 200
                assert other_conns.json()["data"] == []
                assert "Zerodha ReadOnly" not in other_conns.text
                assert "enc_broker_creds_should_never_leak" not in other_conns.text

                # 2. Concurrent duplicate raw upload with X-PDF-Password -> single batch, no plaintext.
                up_results = await asyncio.gather(
                    client.post(
                        f"{_PREFIX}/portfolios/{pid}/imports",
                        headers={
                            **owner_hdr,
                            "Content-Type": "text/csv",
                            "X-PDF-Password": pdf_secret,
                        },
                        params={
                            "source_type": "groww_csv",
                            "original_filename": "s5_concurrent.csv",
                            "account_id": str(aid),
                        },
                        content=csv_payload,
                    ),
                    client.post(
                        f"{_PREFIX}/portfolios/{pid}/imports",
                        headers={
                            **owner_hdr,
                            "Content-Type": "text/csv",
                            "X-PDF-Password": pdf_secret,
                        },
                        params={
                            "source_type": "groww_csv",
                            "original_filename": "s5_concurrent.csv",
                            "account_id": str(aid),
                        },
                        content=csv_payload,
                    ),
                )
                assert sorted(r.status_code for r in up_results) in ([200, 201], [201, 201])
                imp_ids = {r.json()["data"]["id"] for r in up_results}
                assert len(imp_ids) == 1
                imp_id = next(iter(imp_ids))

                _assert_no_plaintext_on_disk(tmp_path, plaintext_sentinel)
                vault_files = [p for p in vault_dir.rglob("*") if p.is_file()]
                assert len(vault_files) == 1
                assert vault_files[0].suffix == ".enc"

                # 3. Parse -> Commit -> Reconcile (concurrent) -> Valuation & Return Metrics.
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

                # Cross-milestone regression: Valuation + Return Metrics (TWR, MWR, XIRR, CAGR).
                for p_date, p_ts, px in (
                    ("2026-12-05", "2026-12-05T16:00:00Z", "3000.00"),
                    ("2026-12-31", "2026-12-31T16:00:00Z", "3200.00"),
                ):
                    pr = await client.post(
                        f"{_PREFIX}/market-data/prices",
                        headers=owner_hdr,
                        json={
                            "instrument_id": str(inst_id),
                            "provider_code": prov_code,
                            "price_date": p_date,
                            "price_timestamp": p_ts,
                            "price_type": "EOD_CLOSE",
                            "close_price": px,
                            "currency": "INR",
                        },
                    )
                    assert pr.status_code == 200

                val_start = await client.post(
                    f"{_PREFIX}/portfolios/{pid}/valuations/compute",
                    headers=owner_hdr,
                    json={"valuation_date": "2026-12-01"},
                )
                assert val_start.status_code == 200
                assert Decimal(val_start.json()["data"]["total_market_value"]) == Decimal(
                    "50000.00"
                )

                val_end = await client.post(
                    f"{_PREFIX}/portfolios/{pid}/valuations/compute",
                    headers=owner_hdr,
                    json={"valuation_date": "2026-12-31"},
                )
                assert val_end.status_code == 200
                val_data = val_end.json()["data"]
                assert Decimal(val_data["valued_market_value"]) == Decimal("16000.00")
                assert Decimal(val_data["cash_value"]) == Decimal("35000.00")
                assert Decimal(val_data["total_market_value"]) == Decimal("51000.00")
                assert val_data["completeness_status"] == "COMPLETE"
                assert val_data["twr_cumulative"] == "0.02000000"
                assert val_data["mwr_cumulative"] == "0.02000000"
                assert val_data["xirr"] is not None and Decimal(val_data["xirr"]) > Decimal("0")
                assert val_data["cagr"] is not None and Decimal(val_data["cagr"]) > Decimal("0")

                # 4. Legacy-backfilled ReconciliationRecord compatibility & immutable resolution.
                factory = async_sessionmaker(
                    bind=db_engine, class_=AsyncSession, expire_on_commit=False
                )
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

                # 5. Systematic security matrix across all Stage 1-4 ingestion/recon endpoints.
                recon_id_str = str(legacy_id)
                matrix_cases: list[tuple[str, str, dict | None, bytes | None]] = [
                    ("GET", f"{_PREFIX}/portfolios/{pid}/imports", None, None),
                    (
                        "POST",
                        f"{_PREFIX}/portfolios/{pid}/imports?source_type=groww_csv&original_filename=sec.csv",
                        None,
                        b"date,type,amount\n2026-12-01,Deposit,100\n",
                    ),
                    ("GET", f"{_PREFIX}/portfolios/{pid}/imports/{imp_id}", None, None),
                    ("GET", f"{_PREFIX}/portfolios/{pid}/imports/{imp_id}/records", None, None),
                    ("POST", f"{_PREFIX}/portfolios/{pid}/imports/{imp_id}/parse", None, None),
                    (
                        "POST",
                        f"{_PREFIX}/portfolios/{pid}/imports/{imp_id}/commit",
                        {"decisions": []},
                        None,
                    ),
                    (
                        "POST",
                        f"{_PREFIX}/portfolios/{pid}/reconciliation/run",
                        {
                            "items": [
                                {
                                    "reconciliation_scope": "CASH_BALANCE",
                                    "source_side": "manual_check",
                                    "statement_date": "2026-12-31",
                                    "external_value": "35000.00",
                                    "unit_or_currency": "INR",
                                }
                            ]
                        },
                        None,
                    ),
                    ("GET", f"{_PREFIX}/portfolios/{pid}/reconciliation/records", None, None),
                    (
                        "POST",
                        f"{_PREFIX}/portfolios/{pid}/reconciliation/records/{recon_id_str}/resolve",
                        {"resolution_status": "ACCEPTED_VARIANCE", "resolution_notes": "sec"},
                        None,
                    ),
                ]
                for method, path, json_body, raw_body in matrix_cases:
                    hdrs = {"Content-Type": "text/csv"} if raw_body is not None else {}
                    # Unauthenticated -> 401
                    r_unauth = await client.request(
                        method, path, headers=hdrs, json=json_body, content=raw_body
                    )
                    assert r_unauth.status_code == 401, f"{method} {path} unauth={r_unauth.status_code}"
                    # Foreign owner -> 404
                    r_other = await client.request(
                        method,
                        path,
                        headers={**other_hdr, **hdrs},
                        json=json_body,
                        content=raw_body,
                    )
                    assert r_other.status_code == 404, f"{method} {path} other={r_other.status_code}"
                    # Viewer -> 403 on writes, 404 on portfolio-scoped reads
                    r_viewer = await client.request(
                        method,
                        path,
                        headers={**viewer_hdr, **hdrs},
                        json=json_body,
                        content=raw_body,
                    )
                    expected_viewer = 403 if method == "POST" else 404
                    assert r_viewer.status_code == expected_viewer, (
                        f"{method} {path} viewer={r_viewer.status_code}"
                    )

                assert (await client.get(f"{_PREFIX}/data-providers")).status_code == 401
                assert (await client.get(f"{_PREFIX}/broker-connections")).status_code == 401
                assert (await client.post(f"{_PREFIX}/vault/cleanup-orphans")).status_code == 401
                assert (
                    await client.post(f"{_PREFIX}/vault/cleanup-orphans", headers=viewer_hdr)
                ).status_code == 403

                # Resolve legacy record cleanly and verify immutability.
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

                # Verify DB has exactly 2 recon records for 2026-12-31.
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

        # Emit controlled secret-bearing log and exception records through RedactingJsonFormatter
        # to prove both message/extra_fields and exc_info are actively scrubbed.
        nested_secret = "tok_secret_123"
        exc_secret = "ExcPdfSecret!77"
        riaan_logger.info(
            "Header X-PDF-Password: %s",
            pdf_secret,
            extra={
                "extra_fields": {
                    "headers": {"x-pdf-password": pdf_secret, "nested_token": nested_secret}
                }
            },
        )
        try:
            raise RuntimeError(f"boom X-PDF-Password={exc_secret}")
        except RuntimeError:
            riaan_logger.exception("Simulated upload failure with secret")

        # Verify formatted JSON logs never recorded any secret or plaintext sentinel.
        logged_output = log_stream.getvalue()
        assert REDACTED in logged_output
        assert pdf_secret not in logged_output
        assert nested_secret not in logged_output
        assert exc_secret not in logged_output
        assert plaintext_sentinel.decode() not in logged_output
    finally:
        riaan_logger.removeHandler(log_handler)
        app_logger.removeHandler(log_handler)


async def test_stage5_oversized_upload_crash_recovery_and_orphan_cleanup_pg(
    db_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_hdr, _, _, owner_id, pid, aid, _, _, _ = await _seed_stage5_context(db_engine)
    vault_dir = tmp_path / "vault_crash"
    settings = make_test_settings(vault_dir=str(vault_dir))
    app = create_app(settings=settings)

    log_stream = io.StringIO()
    log_handler = logging.StreamHandler(log_stream)
    log_handler.setFormatter(RedactingJsonFormatter())
    riaan_logger = logging.getLogger("riaan")
    app_logger = logging.getLogger("app")
    riaan_logger.addHandler(log_handler)
    app_logger.addHandler(log_handler)

    oversized_sentinel = b"OVERSIZED_PLAINTEXT_SENTINEL_112233"
    oversized_payload = oversized_sentinel + (b"A" * (20 * 1024 * 1024 + 1 - len(oversized_sentinel)))
    crash_secret = "CrashPdfSecret!99"
    sys_tmp = Path(tempfile.gettempdir())
    before_tmp = {p.name for p in sys_tmp.iterdir()} if sys_tmp.exists() else set()

    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://testserver",
            ) as client:
                # 1. Oversized upload (> 20 MiB) -> 413, zero vault files, zero plaintext temp files.
                over_resp = await client.post(
                    f"{_PREFIX}/portfolios/{pid}/imports",
                    headers={
                        **owner_hdr,
                        "Content-Type": "text/csv",
                        "X-PDF-Password": crash_secret,
                    },
                    params={"source_type": "groww_csv", "original_filename": "huge.csv"},
                    content=oversized_payload,
                )
                assert over_resp.status_code == 413
                assert not vault_dir.exists() or list(vault_dir.rglob("*")) == []
                after_tmp = {p.name for p in sys_tmp.iterdir()} if sys_tmp.exists() else set()
                for new_name in after_tmp - before_tmp:
                    candidate = sys_tmp / new_name
                    if candidate.is_file():
                        assert oversized_sentinel not in candidate.read_bytes()

                # 2. Simulated DB crash after vault write -> fail-closed cleanup deletes vault file.
                async def _boom(self, row):  # type: ignore[no-untyped-def]
                    raise RuntimeError("simulated DB crash after vault write")

                monkeypatch.setattr(IngestionRepository, "add_import", _boom)
                crash_payload = (
                    "date,type,amount,order_id\n2026-12-01,Deposit,1000,CRASH-1\n"
                ).encode("utf-8")
                crash_resp = await client.post(
                    f"{_PREFIX}/portfolios/{pid}/imports",
                    headers={
                        **owner_hdr,
                        "Content-Type": "text/csv",
                        "X-PDF-Password": crash_secret,
                    },
                    params={
                        "source_type": "groww_csv",
                        "original_filename": "crash.csv",
                        "account_id": str(aid),
                    },
                    content=crash_payload,
                )
                assert crash_resp.status_code == 500
                remaining_vault = [p for p in vault_dir.rglob("*") if p.is_file()]
                assert remaining_vault == []

                factory = async_sessionmaker(
                    bind=db_engine, class_=AsyncSession, expire_on_commit=False
                )
                async with factory() as s:
                    imp_rows = (
                        await s.execute(
                            select(ExternalImport).where(ExternalImport.user_id == owner_id)
                        )
                    ).scalars().all()
                    assert imp_rows == []

                # 3. Orphan cleanup removes unreferenced .enc files while keeping active ones.
                monkeypatch.undo()
                ok_resp = await client.post(
                    f"{_PREFIX}/portfolios/{pid}/imports",
                    headers={**owner_hdr, "Content-Type": "text/csv"},
                    params={
                        "source_type": "groww_csv",
                        "original_filename": "ok.csv",
                        "account_id": str(aid),
                    },
                    content=crash_payload,
                )
                assert ok_resp.status_code == 201
                orphan_file = vault_dir / str(owner_id) / "orphan_leftover.enc"
                orphan_file.parent.mkdir(parents=True, exist_ok=True)
                orphan_file.write_bytes(b"stale-encrypted-bytes")

                cleanup_r = await client.post(
                    f"{_PREFIX}/vault/cleanup-orphans", headers=owner_hdr
                )
                assert cleanup_r.status_code == 200
                assert cleanup_r.json()["data"]["removed_files"] == 1
                assert not orphan_file.exists()
                assert len([p for p in vault_dir.rglob("*.enc") if p.is_file()]) == 1

        # Verify RedactingJsonFormatter scrubbed the PDF password even on 413/500 error paths.
        assert crash_secret not in log_stream.getvalue()
    finally:
        riaan_logger.removeHandler(log_handler)
        app_logger.removeHandler(log_handler)
