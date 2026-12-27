"""Integration tests for append-only hash-chained audit events and tamper detection."""

from __future__ import annotations

import asyncio

import pytest
from app.core.audit import append_audit_event, verify_audit_chain
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


async def test_audit_chain_sequential_and_concurrent_integrity(db_engine: AsyncEngine) -> None:
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async def _write(i: int) -> None:
        async with factory() as s:
            await append_audit_event(
                s,
                event_type="test.concurrent",
                actor_type="system",
                action_metadata={"index": i, "password": "MustBeRedactedValue"},
            )
            await s.commit()

    # Clear first.
    async with db_engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE audit_events"))

    await asyncio.gather(*[_write(i) for i in range(10)])

    async with factory() as s:
        res = await verify_audit_chain(s)
        assert res.valid is True
        assert res.total_events == 10
        assert res.last_seq == 10
        assert res.last_event_hash is not None

        # Verify password field was redacted before persisting.
        meta_rows = (await s.execute(text("SELECT action_metadata::text FROM audit_events"))).scalars().all()
        assert all("MustBeRedactedValue" not in row for row in meta_rows)


async def test_audit_verify_detects_tampered_payload(db_engine: AsyncEngine) -> None:
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    async with db_engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE audit_events"))

    async with factory() as s:
        await append_audit_event(s, event_type="e1", action_metadata={"k": "v1"})
        await append_audit_event(s, event_type="e2", action_metadata={"k": "v2"})
        await s.commit()

    # Simulate privileged out-of-band DB tampering by temporarily disabling the trigger.
    async with db_engine.begin() as conn:
        await conn.execute(text("ALTER TABLE audit_events DISABLE TRIGGER trg_audit_events_append_only"))
        await conn.execute(text("UPDATE audit_events SET action_metadata = '{\"k\": \"EVIL\"}'::jsonb WHERE seq = 1"))
        await conn.execute(text("ALTER TABLE audit_events ENABLE TRIGGER trg_audit_events_append_only"))

    async with factory() as s:
        res = await verify_audit_chain(s)
        assert res.valid is False
        assert res.broken_seq == 1
        assert "does not match" in (res.reason or "")


async def test_audit_api_endpoints(client: AsyncClient) -> None:
    boot = await client.post(
        "/api/v1/auth/bootstrap",
        json={"email": "owner@riaan.local", "display_name": "Owner", "password": "OwnerPassword!2026"},
    )
    headers = {"Authorization": f"Bearer {boot.json()['data']['access_token']}"}

    events_resp = await client.get("/api/v1/audit/events?limit=10", headers=headers)
    assert events_resp.status_code == 200
    assert events_resp.json()["pagination"]["total"] >= 1

    verify_resp = await client.get("/api/v1/audit/verify", headers=headers)
    assert verify_resp.status_code == 200
    assert verify_resp.json()["data"]["valid"] is True
