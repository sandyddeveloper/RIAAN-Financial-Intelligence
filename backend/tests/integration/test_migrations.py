"""Integration tests for Alembic migrations, constraints, and append-only DB triggers."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.conftest import DEFAULT_TEST_DB_URL

pytestmark = pytest.mark.integration

BACKEND_DIR = Path(__file__).resolve().parents[2]


def _run_alembic(*args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["RIAAN_DATABASE_URL"] = DEFAULT_TEST_DB_URL
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


async def test_alembic_upgrade_downgrade_cycle(db_engine: AsyncEngine) -> None:
    _run_alembic("downgrade", "base")
    async with db_engine.connect() as conn:
        tables = (
            await conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename != 'alembic_version'")
            )
        ).scalars().all()
        assert tables == []

    _run_alembic("upgrade", "head")
    async with db_engine.connect() as conn:
        tables = set(
            (
                await conn.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename != 'alembic_version'")
                )
            ).scalars().all()
        )
        assert tables == {
            "users",
            "user_settings",
            "auth_sessions",
            "broker_connections",
            "data_providers",
            "audit_events",
            "system_config",
        }
        provider_count = (await conn.execute(text("SELECT count(*) FROM data_providers"))).scalar_one()
        assert provider_count == 12


async def test_db_check_constraint_blocks_non_readonly_broker(db_engine: AsyncEngine) -> None:
    uid = uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO users (id, email, display_name, password_hash, role, is_active, created_at, updated_at) "
                "VALUES (:id, :email, 'Owner', '$argon2id$dummy', 'owner', true, NOW(), NOW())"
            ),
            {"id": uid, "email": f"check-{uid}@example.local"},
        )
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO broker_connections "
                    "(id, user_id, broker_code, label, access_mode, capabilities, status, metadata_json, created_at, updated_at) "
                    "VALUES (:id, :uid, 'groww', 'bad', 'trade_write', '[]'::jsonb, 'configured', '{}'::jsonb, NOW(), NOW())"
                ),
                {"id": uuid4(), "uid": uid},
            )


async def test_db_trigger_blocks_audit_update_and_delete(db_engine: AsyncEngine) -> None:
    ev_id = uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE audit_events"))
        await conn.execute(
            text(
                "INSERT INTO audit_events "
                "(id, seq, event_type, actor_type, action_metadata, prev_event_hash, event_hash, created_at) "
                "VALUES (:id, 1, 'test.immutable', 'system', '{}'::jsonb, :prev, :curr, NOW())"
            ),
            {"id": ev_id, "prev": "0" * 64, "curr": "a" * 64},
        )

    with pytest.raises(DBAPIError, match="append-only"):
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE audit_events SET event_type = 'tampered' WHERE id = :id"),
                {"id": ev_id},
            )

    with pytest.raises(DBAPIError, match="append-only"):
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM audit_events WHERE id = :id"), {"id": ev_id})
