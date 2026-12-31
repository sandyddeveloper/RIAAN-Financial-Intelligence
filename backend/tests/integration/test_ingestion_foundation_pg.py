"""PostgreSQL 18 integration tests for Stage 1 Provider & Import Foundation."""

from __future__ import annotations

import logging
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from app.accounting.services.vault import EncryptedFileVault
from app.core.audit import verify_audit_chain
from app.core.crypto import SecretCipher
from app.core.security import create_access_token, hash_password
from app.db.models.accounting import ExternalImport
from app.db.models.connections import BrokerConnection
from app.db.models.user import AuthSession, User
from app.main import create_app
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
) -> None:
    owner_hdr, viewer_hdr, owner_id = await _seed_users_and_connections(db_engine)
    vault_dir = tmp_path / "vault"
    settings = make_test_settings(vault_dir=str(vault_dir), max_import_bytes=4096)
    app = create_app(settings=settings)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    caplog.set_level(logging.INFO)
    tmp_root = Path(tempfile.gettempdir())
    before_tmp = {p.name for p in tmp_root.iterdir()}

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

            # 7. Orphan vault cleanup removes unreferenced .enc/.enc.tmp while keeping valid .enc.
            (vault_dir / str(owner_id) / "stale_orphan.enc").write_bytes(b"orphan")
            (vault_dir / str(owner_id) / "crashed.enc.tmp").write_bytes(b"tmp")
            clean_res = await client.post(f"{_PREFIX}/vault/cleanup-orphans", headers=owner_hdr)
            assert clean_res.status_code == 200
            assert clean_res.json()["data"]["removed_files"] == 2
            assert len(list((vault_dir / str(owner_id)).glob("*.enc"))) == 1

    # Verify zero plaintext temp files created and zero secrets/CSV data in logs.
    after_tmp = {p.name for p in tmp_root.iterdir()}
    assert after_tmp == before_tmp
    assert "SuperSecretPdfPassword99" not in caplog.text
    assert "1850.50" not in caplog.text
