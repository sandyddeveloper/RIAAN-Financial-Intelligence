"""PostgreSQL 18 schema & constraint tests for Phase A2.1 Market Data Provider Architecture."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from app.core.security import hash_password
from app.db.models.accounting import (
    MarketDataProbeReservation,
    MarketDataProviderCredential,
    MarketDataSyncRun,
)
from app.db.models.connections import DataProvider
from app.db.models.user import User
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


async def _seed_provider_and_users(engine: AsyncEngine) -> tuple[UUID, UUID, UUID]:
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    u1, u2 = uuid4(), uuid4()
    prov = DataProvider(
        code=f"PROV_{u1.hex[:8]}",
        name="Test Provider",
        category="free_trial",
        base_url="https://api.example.com",
        requires_auth=True,
        rate_limit_rpm=30,
        circuit_state="closed",
        max_half_open_probes=2,
        capabilities_json={"supports_prices": True, "supported_intervals": ["1D"]},
    )
    async with factory() as s:
        pw = hash_password("A21SchemaPass!9")
        s.add_all(
            [
                User(
                    id=u1,
                    email=f"a21-u1-{u1.hex[:8]}@riaan.local",
                    password_hash=pw,
                    display_name="A21 User 1",
                    role="owner",
                ),
                User(
                    id=u2,
                    email=f"a21-u2-{u2.hex[:8]}@riaan.local",
                    password_hash=pw,
                    display_name="A21 User 2",
                    role="owner",
                ),
                prov,
            ]
        )
        await s.commit()
    return prov.id, u1, u2


async def test_a21_data_provider_and_probe_reservation_constraints_pg(
    db_engine: AsyncEngine,
) -> None:
    prov_id, _, _ = await _seed_provider_and_users(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime.now(timezone.utc)

    async with factory() as s:
        # Invalid consecutive_failures < 0 rejected
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(
                    DataProvider(
                        code=f"BAD_{uuid4().hex[:8]}",
                        name="Bad",
                        category="free",
                        consecutive_failures=-1,
                    )
                )
                await s.flush()

        # Invalid max_half_open_probes < 1 rejected
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(
                    DataProvider(
                        code=f"BAD2_{uuid4().hex[:8]}",
                        name="Bad2",
                        category="free",
                        max_half_open_probes=0,
                    )
                )
                await s.flush()

        # Probe reservation: expires_at <= reserved_at rejected
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(
                    MarketDataProbeReservation(
                        provider_id=prov_id,
                        reservation_token=uuid4(),
                        reserved_at=now,
                        expires_at=now,
                    )
                )
                await s.flush()

        # Valid probe reservation + release succeeds
        probe = MarketDataProbeReservation(
            provider_id=prov_id,
            reservation_token=uuid4(),
            reserved_at=now,
            expires_at=now + timedelta(seconds=30),
            released_at=now + timedelta(seconds=5),
        )
        s.add(probe)
        await s.commit()


async def test_a21_provider_credential_ownership_and_uniqueness_pg(
    db_engine: AsyncEngine,
) -> None:
    prov_id, u1, u2 = await _seed_provider_and_users(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as s:
        # system scope with non-null user_id rejected
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(
                    MarketDataProviderCredential(
                        provider_id=prov_id,
                        scope_type="system",
                        user_id=u1,
                        encrypted_secret="enc_bad",
                    )
                )
                await s.flush()

        # user scope with null user_id rejected
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(
                    MarketDataProviderCredential(
                        provider_id=prov_id,
                        scope_type="user",
                        user_id=None,
                        encrypted_secret="enc_bad",
                    )
                )
                await s.flush()

        # One active system + one active per user succeeds
        s.add_all(
            [
                MarketDataProviderCredential(
                    provider_id=prov_id,
                    scope_type="system",
                    user_id=None,
                    encrypted_secret="enc_sys_v1",
                    credential_version=1,
                    encryption_key_version=1,
                ),
                MarketDataProviderCredential(
                    provider_id=prov_id,
                    scope_type="user",
                    user_id=u1,
                    encrypted_secret="enc_u1_v1",
                    credential_version=1,
                    encryption_key_version=1,
                ),
                MarketDataProviderCredential(
                    provider_id=prov_id,
                    scope_type="user",
                    user_id=u2,
                    encrypted_secret="enc_u2_v1",
                    credential_version=1,
                    encryption_key_version=1,
                ),
                # Inactive rotated system credential does NOT collide with active system credential
                MarketDataProviderCredential(
                    provider_id=prov_id,
                    scope_type="system",
                    user_id=None,
                    encrypted_secret="enc_sys_old",
                    credential_version=0 + 1,
                    encryption_key_version=1,
                    auth_status="rotated",
                    is_active=False,
                ),
            ]
        )
        await s.commit()

        # Second active system credential rejected by partial unique index
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(
                    MarketDataProviderCredential(
                        provider_id=prov_id,
                        scope_type="system",
                        user_id=None,
                        encrypted_secret="enc_sys_dup",
                    )
                )
                await s.flush()

        # Second active user credential for same (provider, user) rejected
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(
                    MarketDataProviderCredential(
                        provider_id=prov_id,
                        scope_type="user",
                        user_id=u1,
                        encrypted_secret="enc_u1_dup",
                    )
                )
                await s.flush()


async def test_a21_sync_run_lifecycle_counts_and_idempotency_pg(
    db_engine: AsyncEngine,
) -> None:
    prov_id, u1, _ = await _seed_provider_and_users(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    sha = "a" * 64

    async with factory() as s:
        # COMPLETED with mismatched sum != requested_count rejected
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(
                    MarketDataSyncRun(
                        user_id=u1,
                        provider_id=prov_id,
                        run_type="PRICES",
                        status="COMPLETED",
                        requested_count=5,
                        ingested_count=3,
                        skipped_count=1,
                        error_count=0,
                        request_sha256=sha,
                        started_at=now,
                        completed_at=now,
                        heartbeat_at=now,
                    )
                )
                await s.flush()

        # RUNNING with non-null completed_at rejected
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(
                    MarketDataSyncRun(
                        user_id=u1,
                        provider_id=prov_id,
                        run_type="PRICES",
                        status="RUNNING",
                        requested_count=5,
                        request_sha256=sha,
                        started_at=now,
                        completed_at=now,
                        heartbeat_at=now,
                    )
                )
                await s.flush()

        # from_date > to_date rejected
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(
                    MarketDataSyncRun(
                        user_id=u1,
                        provider_id=prov_id,
                        run_type="FX_RATES",
                        status="RUNNING",
                        requested_count=2,
                        from_date=date(2025, 12, 31),
                        to_date=date(2025, 1, 1),
                        request_sha256=sha,
                        started_at=now,
                        heartbeat_at=now,
                    )
                )
                await s.flush()

        # Valid COMPLETED + valid FAILED (partial counts <= requested) + idempotency uniqueness
        r1 = MarketDataSyncRun(
            user_id=u1,
            provider_id=prov_id,
            run_type="PRICES",
            status="COMPLETED",
            requested_count=5,
            ingested_count=4,
            skipped_count=1,
            error_count=0,
            from_date=date(2025, 1, 1),
            to_date=date(2025, 1, 31),
            request_sha256=sha,
            idempotency_key="sync-key-1",
            started_at=now,
            completed_at=now,
            heartbeat_at=now,
        )
        r2 = MarketDataSyncRun(
            user_id=u1,
            provider_id=prov_id,
            run_type="PRICES",
            status="FAILED",
            requested_count=5,
            ingested_count=1,
            skipped_count=0,
            error_count=1,
            request_sha256=sha,
            idempotency_key=None,
            failure_category="TRANSIENT_TIMEOUT",
            started_at=now,
            completed_at=now,
            heartbeat_at=now,
        )
        s.add_all([r1, r2])
        await s.commit()

        # Duplicate (user_id, provider_id, idempotency_key) rejected
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(
                    MarketDataSyncRun(
                        user_id=u1,
                        provider_id=prov_id,
                        run_type="PRICES",
                        status="RUNNING",
                        requested_count=5,
                        request_sha256=sha,
                        idempotency_key="sync-key-1",
                        started_at=now,
                        heartbeat_at=now,
                    )
                )
                await s.flush()
