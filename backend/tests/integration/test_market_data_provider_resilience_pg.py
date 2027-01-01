"""PostgreSQL 18 integration tests for Phase A2.2 Credential Resolver & Resilience Coordinator."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from app.accounting.services.market_data_providers import (
    KeyringSecretCipher,
    ProviderAuthError,
    ProviderCircuitOpenError,
    ProviderCredentialDecryptionError,
    ProviderCredentialResolver,
    ProviderDataValidationError,
    ProviderRateLimitError,
    ProviderResilienceCoordinator,
    ProviderTransientError,
)
from app.core.security import hash_password
from app.db.models.accounting import MarketDataProbeReservation, MarketDataProviderCredential
from app.db.models.connections import DataProvider
from app.db.models.user import User
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


async def _seed_provider(
    engine: AsyncEngine,
    *,
    requires_auth: bool = True,
    rate_limit_rpm: int = 10,
    max_half_open_probes: int = 1,
) -> tuple[UUID, UUID, UUID]:
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    u1, u2 = uuid4(), uuid4()
    prov = DataProvider(
        code=f"A22_{u1.hex[:8]}",
        name="A22 Test Provider",
        category="free_trial",
        base_url="https://api.example.com",
        requires_auth=requires_auth,
        rate_limit_rpm=rate_limit_rpm,
        circuit_state="closed",
        max_half_open_probes=max_half_open_probes,
    )
    async with factory() as s:
        pw = hash_password("A22ResilPass!9")
        s.add_all(
            [
                User(
                    id=u1,
                    email=f"a22-u1-{u1.hex[:8]}@riaan.local",
                    password_hash=pw,
                    display_name="A22 U1",
                    role="owner",
                ),
                User(
                    id=u2,
                    email=f"a22-u2-{u2.hex[:8]}@riaan.local",
                    password_hash=pw,
                    display_name="A22 U2",
                    role="owner",
                ),
                prov,
            ]
        )
        await s.commit()
    return prov.id, u1, u2


async def test_a22_credential_resolver_byok_system_and_decryption_failure_pg(
    db_engine: AsyncEngine,
) -> None:
    prov_id, u1, u2 = await _seed_provider(db_engine, requires_auth=True)
    pub_prov_id, _, _ = await _seed_provider(db_engine, requires_auth=False)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    k1 = Fernet.generate_key().decode("utf-8")
    k2 = Fernet.generate_key().decode("utf-8")
    keyring = KeyringSecretCipher({1: k1, 2: k2}, primary_version=2)

    ct_sys, ver_sys = KeyringSecretCipher({1: k1}, primary_version=1).encrypt("sys-key-v1")
    ct_u1, ver_u1 = keyring.encrypt("user1-byok-key")

    async with factory() as s:
        s.add_all(
            [
                MarketDataProviderCredential(
                    provider_id=prov_id,
                    scope_type="system",
                    user_id=None,
                    encrypted_secret=ct_sys,
                    credential_version=1,
                    encryption_key_version=ver_sys,
                ),
                MarketDataProviderCredential(
                    provider_id=prov_id,
                    scope_type="user",
                    user_id=u1,
                    encrypted_secret=ct_u1,
                    credential_version=1,
                    encryption_key_version=ver_u1,
                ),
            ]
        )
        await s.commit()

        prov = (await s.execute(select(DataProvider).where(DataProvider.id == prov_id))).scalar_one()
        pub_prov = (
            await s.execute(select(DataProvider).where(DataProvider.id == pub_prov_id))
        ).scalar_one()

        resolver = ProviderCredentialResolver(s, keyring)

        # Public provider skips credential lookup
        res_pub = await resolver.resolve_for_provider(provider=pub_prov, user_id=u1)
        assert res_pub.api_key is None
        assert res_pub.scope_type == "none"

        # u1 gets BYOK user credential; u2 falls back to system credential
        res_u1 = await resolver.resolve_for_provider(provider=prov, user_id=u1)
        assert res_u1.scope_type == "user"
        assert res_u1.api_key == "user1-byok-key"

        res_u2 = await resolver.resolve_for_provider(provider=prov, user_id=u2)
        assert res_u2.scope_type == "system"
        assert res_u2.api_key == "sys-key-v1"

        # Decryption failure marks credential auth_status='invalid' even if caller rolls back
        bad_ring = KeyringSecretCipher({1: k1}, primary_version=1)  # missing key version 2
        with pytest.raises(ProviderCredentialDecryptionError):
            await ProviderCredentialResolver(
                s, bad_ring, session_factory=factory
            ).resolve_for_provider(provider=prov, user_id=u1)
        await s.rollback()

        u1_cred = (
            await s.execute(
                select(MarketDataProviderCredential).where(
                    MarketDataProviderCredential.provider_id == prov_id,
                    MarketDataProviderCredential.user_id == u1,
                )
            )
        ).scalar_one()
        assert u1_cred.auth_status == "invalid"


async def test_a22_concurrent_rate_limit_circuit_breaker_and_probe_leases_pg(
    db_engine: AsyncEngine,
) -> None:
    # 1. rate_limit_rpm=0 disables requests
    disabled_prov_id, _, _ = await _seed_provider(db_engine, rate_limit_rpm=0)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    coord = ProviderResilienceCoordinator(
        factory, probe_ttl_seconds=30, cooldown_seconds=60, failure_threshold=2
    )
    with pytest.raises(ProviderRateLimitError):
        await coord.acquire_dispatch_permit(provider_id=disabled_prov_id)

    # 2. Shared concurrent rate limiter: 10 concurrent workers, rpm=4 -> exactly 4 permitted
    prov_id, _, _ = await _seed_provider(db_engine, rate_limit_rpm=4, max_half_open_probes=1)

    async def _try_acquire() -> bool:
        try:
            await coord.acquire_dispatch_permit(provider_id=prov_id)
            return True
        except ProviderRateLimitError:
            return False

    results = await asyncio.gather(*[_try_acquire() for _ in range(10)])
    assert sum(1 for ok in results if ok) == 4

    # 3. Circuit breaker: non-transient errors do NOT trip circuit; 2 transient errors trip 'open'
    prov_cb_id, _, _ = await _seed_provider(db_engine, rate_limit_rpm=50, max_half_open_probes=1)
    t0 = datetime.now(timezone.utc)
    p1 = await coord.acquire_dispatch_permit(provider_id=prov_cb_id, now_utc=t0)
    await coord.record_failure(permit=p1, error=ProviderAuthError("bad key"), now_utc=t0)
    await coord.record_failure(
        permit=p1, error=ProviderDataValidationError("bad payload"), now_utc=t0
    )

    async with factory() as s:
        prov = (await s.execute(select(DataProvider).where(DataProvider.id == prov_cb_id))).scalar_one()
        assert prov.circuit_state == "closed"
        assert prov.consecutive_failures == 0

    # Two transient errors trip 'open'
    p2 = await coord.acquire_dispatch_permit(provider_id=prov_cb_id, now_utc=t0)
    await coord.record_failure(permit=p2, error=ProviderTransientError("503"), now_utc=t0)
    p3 = await coord.acquire_dispatch_permit(provider_id=prov_cb_id, now_utc=t0)
    await coord.record_failure(permit=p3, error=ProviderTransientError("503"), now_utc=t0)

    with pytest.raises(ProviderCircuitOpenError):
        await coord.acquire_dispatch_permit(
            provider_id=prov_cb_id, now_utc=t0 + timedelta(seconds=10)
        )

    # After cooldown, transitions to half_open and enforces max_half_open_probes=1
    t_half = t0 + timedelta(seconds=65)
    probe_1 = await coord.acquire_dispatch_permit(provider_id=prov_cb_id, now_utc=t_half)
    assert probe_1.circuit_state == "half_open"
    assert probe_1.reservation_token is not None

    with pytest.raises(ProviderCircuitOpenError):
        await coord.acquire_dispatch_permit(
            provider_id=prov_cb_id, now_utc=t_half + timedelta(seconds=1)
        )

    # Expired probe lease (>30s) is reclaimed automatically; success closes circuit
    t_reclaim = t_half + timedelta(seconds=35)
    probe_2 = await coord.acquire_dispatch_permit(provider_id=prov_cb_id, now_utc=t_reclaim)
    await coord.record_success(permit=probe_2, now_utc=t_reclaim + timedelta(seconds=1))

    async with factory() as s:
        prov = (await s.execute(select(DataProvider).where(DataProvider.id == prov_cb_id))).scalar_one()
        assert prov.circuit_state == "closed"
        assert prov.consecutive_failures == 0
        unreleased = (
            await s.execute(
                select(MarketDataProbeReservation).where(
                    MarketDataProbeReservation.provider_id == prov_cb_id,
                    MarketDataProbeReservation.released_at.is_(None),
                )
            )
        ).scalars().all()
        assert unreleased == []

    # 4. execute_with_retry consumes shared rate-limit slot per attempt
    prov_retry_id, _, _ = await _seed_provider(db_engine, rate_limit_rpm=2)
    coord_retry = ProviderResilienceCoordinator(factory, failure_threshold=5)
    attempts = 0

    async def _flaky_op() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise ProviderTransientError("transient")
        return "ok"

    # Attempt 1 + Attempt 2 consume all 2 RPM slots; Attempt 3 hits local ProviderRateLimitError
    with pytest.raises(ProviderRateLimitError):
        await coord_retry.execute_with_retry(
            provider_id=prov_retry_id,
            operation=_flaky_op,
            max_attempts=3,
            base_backoff_seconds=0.01,
            max_backoff_seconds=0.02,
        )
    assert attempts == 2

    # 5. Stale closed-state success must NOT close a circuit that has since tripped open
    prov_race_id, _, _ = await _seed_provider(db_engine, rate_limit_rpm=50)
    t_race = datetime.now(timezone.utc)
    stale_permit = await coord.acquire_dispatch_permit(provider_id=prov_race_id, now_utc=t_race)
    fail_permit_1 = await coord.acquire_dispatch_permit(provider_id=prov_race_id, now_utc=t_race)
    fail_permit_2 = await coord.acquire_dispatch_permit(provider_id=prov_race_id, now_utc=t_race)
    await coord.record_failure(
        permit=fail_permit_1, error=ProviderTransientError("503"), now_utc=t_race
    )
    await coord.record_failure(
        permit=fail_permit_2, error=ProviderTransientError("503"), now_utc=t_race
    )
    # Older closed-state permit now succeeds -> circuit must remain 'open'
    await coord.record_success(
        permit=stale_permit, now_utc=t_race + timedelta(seconds=1)
    )
    async with factory() as s:
        prov_race = (
            await s.execute(select(DataProvider).where(DataProvider.id == prov_race_id))
        ).scalar_one()
        assert prov_race.circuit_state == "open"
        assert prov_race.cooldown_until is not None
        assert prov_race.consecutive_failures >= 2

    # 6. Strict total_budget_seconds deadline aborts slow operations
    prov_budget_id, _, _ = await _seed_provider(db_engine, rate_limit_rpm=50)

    async def _slow_op() -> str:
        await asyncio.sleep(0.25)
        return "too-late"

    with pytest.raises(ProviderTransientError) as exc_budget:
        await coord_retry.execute_with_retry(
            provider_id=prov_budget_id,
            operation=_slow_op,
            max_attempts=3,
            total_budget_seconds=0.05,
        )
    assert exc_budget.value.failure_category == "RETRY_BUDGET_EXCEEDED"

    # 7. Concurrent half-open probes (max_half_open_probes=2): both completion orders
    # Order A: Probe 1 succeeds (closes circuit) -> Probe 2 fails (counted as 1 normal closed failure)
    prov_ho_a, _, _ = await _seed_provider(db_engine, rate_limit_rpm=50, max_half_open_probes=2)
    t_ho = datetime.now(timezone.utc)
    for _ in range(2):
        p_t = await coord.acquire_dispatch_permit(provider_id=prov_ho_a, now_utc=t_ho)
        await coord.record_failure(permit=p_t, error=ProviderTransientError("503"), now_utc=t_ho)
    t_ho_open = t_ho + timedelta(seconds=65)
    ho_p1 = await coord.acquire_dispatch_permit(provider_id=prov_ho_a, now_utc=t_ho_open)
    ho_p2 = await coord.acquire_dispatch_permit(provider_id=prov_ho_a, now_utc=t_ho_open)
    assert ho_p1.circuit_state == "half_open"
    assert ho_p2.circuit_state == "half_open"
    await coord.record_success(permit=ho_p1, now_utc=t_ho_open + timedelta(seconds=1))
    await coord.record_failure(
        permit=ho_p2,
        error=ProviderTransientError("503"),
        now_utc=t_ho_open + timedelta(seconds=2),
    )
    async with factory() as s:
        p_a = (await s.execute(select(DataProvider).where(DataProvider.id == prov_ho_a))).scalar_one()
        assert p_a.circuit_state == "closed"
        assert p_a.consecutive_failures == 1

    # Order B: Probe 1 fails (re-opens circuit) -> Probe 2 succeeds (stays 'open', fail-closed)
    prov_ho_b, _, _ = await _seed_provider(db_engine, rate_limit_rpm=50, max_half_open_probes=2)
    for _ in range(2):
        p_t = await coord.acquire_dispatch_permit(provider_id=prov_ho_b, now_utc=t_ho)
        await coord.record_failure(permit=p_t, error=ProviderTransientError("503"), now_utc=t_ho)
    ho_b1 = await coord.acquire_dispatch_permit(provider_id=prov_ho_b, now_utc=t_ho_open)
    ho_b2 = await coord.acquire_dispatch_permit(provider_id=prov_ho_b, now_utc=t_ho_open)
    await coord.record_failure(
        permit=ho_b1,
        error=ProviderTransientError("503"),
        now_utc=t_ho_open + timedelta(seconds=1),
    )
    await coord.record_success(permit=ho_b2, now_utc=t_ho_open + timedelta(seconds=2))
    async with factory() as s:
        p_b = (await s.execute(select(DataProvider).where(DataProvider.id == prov_ho_b))).scalar_one()
        assert p_b.circuit_state == "open"
        assert p_b.cooldown_until is not None

    # 8. Operation's own TimeoutError before deadline -> OPERATION_TIMEOUT (retried) & delayed permit -> RETRY_BUDGET_EXCEEDED
    prov_to_id, _, _ = await _seed_provider(db_engine, rate_limit_rpm=50)
    to_calls = 0

    async def _op_timeout_then_ok() -> str:
        nonlocal to_calls
        to_calls += 1
        if to_calls == 1:
            raise TimeoutError("socket read timeout")
        return "recovered"

    assert (
        await coord_retry.execute_with_retry(
            provider_id=prov_to_id,
            operation=_op_timeout_then_ok,
            max_attempts=2,
            base_backoff_seconds=0.01,
            max_backoff_seconds=0.01,
            total_budget_seconds=5.0,
        )
        == "recovered"
    )
    assert to_calls == 2

    # Delayed permit acquisition exceeding total_budget_seconds -> RETRY_BUDGET_EXCEEDED
    orig_acquire = coord_retry.acquire_dispatch_permit

    async def _slow_acquire(*, provider_id: UUID, now_utc: datetime | None = None):
        await asyncio.sleep(0.25)
        return await orig_acquire(provider_id=provider_id, now_utc=now_utc)

    coord_slow = ProviderResilienceCoordinator(factory, failure_threshold=5)
    coord_slow.acquire_dispatch_permit = _slow_acquire  # type: ignore[method-assign]
    with pytest.raises(ProviderTransientError) as exc_permit_to:
        await coord_slow.execute_with_retry(
            provider_id=prov_to_id,
            operation=_op_timeout_then_ok,
            max_attempts=2,
            total_budget_seconds=0.05,
        )
    assert exc_permit_to.value.failure_category == "RETRY_BUDGET_EXCEEDED"
