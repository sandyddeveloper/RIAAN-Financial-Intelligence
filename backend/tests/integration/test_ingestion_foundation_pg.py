"""PostgreSQL 18 integration tests for Stage 1 Provider & Import Foundation."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from app.accounting.errors import InvalidFinancialValueError
from app.accounting.repositories.ingestion import IngestionRepository
from app.accounting.services.ingestion_service import ImportFoundationService
from app.accounting.services.vault import EncryptedFileVault
from app.core.audit import verify_audit_chain
from app.core.crypto import SecretCipher
from app.core.security import create_access_token, hash_password
from app.db.models.accounting import ExternalImport, ImportRecord
from app.db.models.connections import BrokerConnection
from app.db.models.user import AuthSession, User
from app.main import create_app
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import TEST_FERNET_KEY, TEST_JWT_SECRET, make_test_settings

pytestmark = pytest.mark.integration

_PREFIX = "/api/v1"


async def _seed_users_and_connections(
    engine: AsyncEngine,
) -> tuple[dict[str, str], dict[str, str], UUID]:
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    owner_id, viewer_id = uuid4(), uuid4()
    owner_sess, viewer_sess = uuid4(), uuid4()
    cipher = SecretCipher(TEST_FERNET_KEY)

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
                        email="ing_owner@riaan.local",
                        display_name="Owner",
                        password_hash=pw,
                        role="owner",
                        is_active=True,
                    ),
                    User(
                        id=viewer_id,
                        email="ing_viewer@riaan.local",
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
            session.add(
                BrokerConnection(
                    user_id=owner_id,
                    broker_code="groww",
                    label="Groww Main",
                    access_mode="read_only",
                    capabilities=["read_holdings", "read_trades"],
                    secret_ref_encrypted=cipher.encrypt("keyring://riaan/groww_slot1"),
                    status="configured",
                )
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
        owner_id,
    )


async def test_stage1_providers_vault_raw_upload_guards_and_failed_audit_pg(
    db_engine: AsyncEngine,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_hdr, viewer_hdr, owner_id = await _seed_users_and_connections(db_engine)
    vault_dir = tmp_path / "vault"
    isolated_tmp = tmp_path / "isolated_tmp"
    isolated_tmp.mkdir()
    for env_var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(env_var, str(isolated_tmp))
    monkeypatch.setattr(tempfile, "tempdir", str(isolated_tmp))

    settings = make_test_settings(vault_dir=str(vault_dir), max_import_bytes=4096)
    app = create_app(settings=settings)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    caplog.set_level(logging.INFO)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # 1. Provider & BrokerConnection read endpoints.
            provs = await client.get(f"{_PREFIX}/data-providers", headers=owner_hdr)
            assert provs.status_code == 200
            codes = {p["code"] for p in provs.json()["data"]}
            assert "nse_bhavcopy" in codes

            prov_one = await client.get(f"{_PREFIX}/data-providers/nse_bhavcopy", headers=owner_hdr)
            assert prov_one.status_code == 200
            assert prov_one.json()["data"]["is_read_only"] is True

            conns = await client.get(f"{_PREFIX}/broker-connections", headers=owner_hdr)
            assert conns.status_code == 200
            assert len(conns.json()["data"]) == 1
            assert conns.json()["data"][0]["secret_ref_masked"] == "****lot1"
            assert "secret_ref_encrypted" not in conns.json()["data"][0]

            # 2. Create two portfolios to test SHA-256 scope isolation.
            p1 = (
                await client.post(
                    f"{_PREFIX}/portfolios",
                    headers=owner_hdr,
                    json={"name": "IngPort1", "base_currency": "INR", "is_default": True},
                )
            ).json()["data"]["id"]
            p2 = (
                await client.post(
                    f"{_PREFIX}/portfolios",
                    headers=owner_hdr,
                    json={"name": "IngPort2", "base_currency": "INR"},
                )
            ).json()["data"]["id"]

            # 3. Security checks: unauth -> 401; viewer write -> 403.
            csv_bytes = b"date,symbol,qty,price\n2026-12-30,INFY,10,1850.50\n"
            assert (
                await client.post(
                    f"{_PREFIX}/portfolios/{p1}/imports",
                    params={"source_type": "groww_csv", "original_filename": "g.csv"},
                    content=csv_bytes,
                )
            ).status_code == 401
            assert (
                await client.post(
                    f"{_PREFIX}/portfolios/{p1}/imports",
                    headers=viewer_hdr,
                    params={"source_type": "groww_csv", "original_filename": "g.csv"},
                    content=csv_bytes,
                )
            ).status_code == 403

            # 4. Raw-body upload with X-PDF-Password & path-traversal filename.
            up1 = await client.post(
                f"{_PREFIX}/portfolios/{p1}/imports",
                headers={
                    **owner_hdr,
                    "Content-Type": "text/csv",
                    "X-PDF-Password": "SuperSecretPdfPassword99",
                },
                params={"source_type": "groww_csv", "original_filename": "../../groww_trades.csv"},
                content=csv_bytes,
            )
            assert up1.status_code == 201
            d1 = up1.json()["data"]
            assert d1["status"] == "UPLOADED"
            assert d1["idempotent_replay"] is False
            assert d1["original_filename"] == "groww_trades.csv"

            # Verify vault contains ciphertext only (no plaintext) and decrypts to exact bytes.
            enc_files = list((vault_dir / str(owner_id)).glob("*.enc"))
            assert len(enc_files) == 1
            assert b"INFY" not in enc_files[0].read_bytes()
            async with factory() as s:
                imp_row = (
                    await s.execute(select(ExternalImport).where(ExternalImport.id == UUID(d1["id"])))
                ).scalar_one()
                decrypted = EncryptedFileVault(vault_dir).read_decrypted(
                    encrypted_path_token=imp_row.vault_path_encrypted or "",
                    cipher=SecretCipher(TEST_FERNET_KEY),
                )
                assert decrypted == csv_bytes

            # Idempotent replay on same portfolio.
            up_dup = await client.post(
                f"{_PREFIX}/portfolios/{p1}/imports",
                headers={**owner_hdr, "Content-Type": "text/csv"},
                params={"source_type": "groww_csv", "original_filename": "groww_trades.csv"},
                content=csv_bytes,
            )
            assert up_dup.status_code == 201
            assert up_dup.json()["data"]["id"] == d1["id"]
            assert up_dup.json()["data"]["idempotent_replay"] is True

            # Cross-portfolio duplicate SHA-256 -> 409 without leaking p1 import_id.
            up_cross = await client.post(
                f"{_PREFIX}/portfolios/{p2}/imports",
                headers={**owner_hdr, "Content-Type": "text/csv"},
                params={"source_type": "groww_csv", "original_filename": "groww_trades.csv"},
                content=csv_bytes,
            )
            assert up_cross.status_code == 409
            assert d1["id"] not in up_cross.text

            # Cross-user GET import -> 404.
            assert (
                await client.get(f"{_PREFIX}/portfolios/{p1}/imports/{d1['id']}", headers=viewer_hdr)
            ).status_code == 404

            # 5. Oversized (>4096 bytes) upload -> 413 Payload Too Large, zero vault files added.
            big_bytes = b"a,b\n" + (b"1,2\n" * 1500)
            up_big = await client.post(
                f"{_PREFIX}/portfolios/{p1}/imports",
                headers={**owner_hdr, "Content-Type": "text/csv"},
                params={"source_type": "groww_csv", "original_filename": "big.csv"},
                content=big_bytes,
            )
            assert up_big.status_code == 413
            assert len(list((vault_dir / str(owner_id)).glob("*.enc"))) == 1

            # 6. Formula-injection CSV -> 422 + persisted FAILED audit record + zero extra vault files.
            bad_csv = b"symbol,formula\nINFY,=CMD('calc')\n"
            up_bad = await client.post(
                f"{_PREFIX}/portfolios/{p1}/imports",
                headers={**owner_hdr, "Content-Type": "text/csv"},
                params={"source_type": "groww_csv", "original_filename": "bad.csv"},
                content=bad_csv,
            )
            assert up_bad.status_code == 422
            assert len(list((vault_dir / str(owner_id)).glob("*.enc"))) == 1
            async with factory() as s:
                failed = (
                    await s.execute(
                        select(ExternalImport).where(ExternalImport.status == "FAILED")
                    )
                ).scalars().all()
                assert len(failed) == 1
                assert failed[0].vault_path_encrypted is None
                audit_res = await verify_audit_chain(s)
                assert audit_res.valid is True

            # 7. Orphan vault cleanup removes unreferenced .enc & stale .enc.tmp while keeping valid .enc & fresh .enc.tmp.
            (vault_dir / str(owner_id) / "stale_orphan.enc").write_bytes(b"orphan")
            stale_tmp = vault_dir / str(owner_id) / "crashed.enc.tmp"
            stale_tmp.write_bytes(b"tmp")
            old_ts = time.time() - 600
            os.utime(stale_tmp, (old_ts, old_ts))
            fresh_tmp = vault_dir / str(owner_id) / "active_upload.enc.tmp"
            fresh_tmp.write_bytes(b"active")

            clean_res = await client.post(f"{_PREFIX}/vault/cleanup-orphans", headers=owner_hdr)
            assert clean_res.status_code == 200
            assert clean_res.json()["data"]["removed_files"] == 2
            assert len(list((vault_dir / str(owner_id)).glob("*.enc"))) == 1
            assert fresh_tmp.exists()
            fresh_tmp.unlink()

            # 8. Fail-closed orphan cleanup when decryption key does not match DB token.
            wrong_cipher = SecretCipher(Fernet.generate_key().decode("utf-8"))
            async with factory() as s:
                async with s.begin():
                    svc = ImportFoundationService(
                        s, cipher=wrong_cipher, vault=EncryptedFileVault(vault_dir)
                    )
                    with pytest.raises(InvalidFinancialValueError, match="aborting orphan cleanup"):
                        await svc.cleanup_orphan_vault_files(user_id=owner_id)
            assert len(list((vault_dir / str(owner_id)).glob("*.enc"))) == 1

            # 9. Concurrent upload deduplication: same portfolio (1 created + 1 replay) & cross-portfolio (1 created + 1 409).
            conc_csv = b"date,symbol,qty,price\n2026-12-31,TCS,5,4100.00\n"
            r_a, r_b = await asyncio.gather(
                client.post(
                    f"{_PREFIX}/portfolios/{p1}/imports",
                    headers={**owner_hdr, "Content-Type": "text/csv"},
                    params={"source_type": "groww_csv", "original_filename": "conc1.csv"},
                    content=conc_csv,
                ),
                client.post(
                    f"{_PREFIX}/portfolios/{p1}/imports",
                    headers={**owner_hdr, "Content-Type": "text/csv"},
                    params={"source_type": "groww_csv", "original_filename": "conc1.csv"},
                    content=conc_csv,
                ),
            )
            assert r_a.status_code == 201 and r_b.status_code == 201
            assert r_a.json()["data"]["id"] == r_b.json()["data"]["id"]
            assert {r_a.json()["data"]["idempotent_replay"], r_b.json()["data"]["idempotent_replay"]} == {False, True}

            cross_csv = b"date,symbol,qty,price\n2026-12-31,RELIANCE,3,2900.00\n"
            c_a, c_b = await asyncio.gather(
                client.post(
                    f"{_PREFIX}/portfolios/{p1}/imports",
                    headers={**owner_hdr, "Content-Type": "text/csv"},
                    params={"source_type": "groww_csv", "original_filename": "cross.csv"},
                    content=cross_csv,
                ),
                client.post(
                    f"{_PREFIX}/portfolios/{p2}/imports",
                    headers={**owner_hdr, "Content-Type": "text/csv"},
                    params={"source_type": "groww_csv", "original_filename": "cross.csv"},
                    content=cross_csv,
                ),
            )
            assert sorted([c_a.status_code, c_b.status_code]) == [201, 409]

            # 10. Cleanup waits for active upload holding shared vault lock.
            lock_acquired = asyncio.Event()
            release_upload = asyncio.Event()

            async def _hold_shared_vault_lock() -> None:
                async with factory() as s_lock:
                    async with s_lock.begin():
                        await IngestionRepository(s_lock).acquire_vault_shared_lock(user_id=owner_id)
                        lock_acquired.set()
                        await release_upload.wait()

            holder_task = asyncio.create_task(_hold_shared_vault_lock())
            await lock_acquired.wait()
            cleanup_task = asyncio.create_task(
                client.post(f"{_PREFIX}/vault/cleanup-orphans", headers=owner_hdr)
            )
            await asyncio.sleep(0.15)
            assert not cleanup_task.done()
            release_upload.set()
            await holder_task
            clean_after = await cleanup_task
            assert clean_after.status_code == 200
            assert len(list((vault_dir / str(owner_id)).glob("*.enc"))) == 3

            # 11. Failed-import retry: valid bytes initially rejected for bad MIME -> FAILED,
            # then retried with corrected MIME -> updates existing record to UPLOADED cleanly.
            retry_csv = b"date,symbol,qty,price\n2026-12-31,HDFCBANK,2,1750.00\n"
            fail_mime = await client.post(
                f"{_PREFIX}/portfolios/{p1}/imports",
                headers={**owner_hdr, "Content-Type": "application/xml"},
                params={"source_type": "groww_csv", "original_filename": "retry.csv"},
                content=retry_csv,
            )
            assert fail_mime.status_code == 422

            retry_ok = await client.post(
                f"{_PREFIX}/portfolios/{p1}/imports",
                headers={**owner_hdr, "Content-Type": "text/csv"},
                params={"source_type": "groww_csv", "original_filename": "retry.csv"},
                content=retry_csv,
            )
            assert retry_ok.status_code == 201
            assert retry_ok.json()["data"]["status"] == "UPLOADED"
            assert retry_ok.json()["data"]["error_summary"] is None

            # 12. Failed import with staged ImportRecord / counters / vault ref cannot be retried in place.
            non_retryable_csv = b"date,symbol,qty,price\n2026-12-31,INFY,3,1900.00\n"
            staged_then_failed = await client.post(
                f"{_PREFIX}/portfolios/{p1}/imports",
                headers={**owner_hdr, "Content-Type": "text/csv"},
                params={"source_type": "groww_csv", "original_filename": "parse_fail.csv"},
                content=non_retryable_csv,
            )
            assert staged_then_failed.status_code == 201
            parse_fail_id = UUID(staged_then_failed.json()["data"]["id"])
            vault_count_before = len(list((vault_dir / str(owner_id)).glob("*.enc")))

            async with factory() as s:
                imp = await s.get(ExternalImport, parse_fail_id)
                assert imp is not None
                original_vault_token = imp.vault_path_encrypted
                assert original_vault_token is not None
                imp.status = "FAILED"
                imp.total_rows = 1
                imp.error_rows = 1
                imp.error_summary = "Parse failure after staging"
                s.add(
                    ImportRecord(
                        import_id=imp.id,
                        user_id=owner_id,
                        portfolio_id=UUID(p1),
                        row_number=1,
                        record_kind="transaction",
                        status="INVALID",
                        raw_payload_encrypted="enc:row1",
                    )
                )
                await s.commit()

            rejected_retry = await client.post(
                f"{_PREFIX}/portfolios/{p1}/imports",
                headers={**owner_hdr, "Content-Type": "text/csv"},
                params={"source_type": "groww_csv", "original_filename": "parse_fail.csv"},
                content=non_retryable_csv,
            )
            assert rejected_retry.status_code == 409
            assert len(list((vault_dir / str(owner_id)).glob("*.enc"))) == vault_count_before

            async with factory() as s:
                preserved = await s.get(ExternalImport, parse_fail_id)
                assert preserved is not None
                assert preserved.status == "FAILED"
                assert preserved.vault_path_encrypted == original_vault_token
                assert preserved.total_rows == 1
                assert (await verify_audit_chain(s)).valid is True

    # Verify zero plaintext temp files created in isolated temp dir and zero secrets/CSV data in logs.
    assert list(isolated_tmp.iterdir()) == []
    assert "SuperSecretPdfPassword99" not in caplog.text
    assert "1850.50" not in caplog.text
