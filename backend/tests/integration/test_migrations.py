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


FOUNDATION_TABLES = {
    "users",
    "user_settings",
    "auth_sessions",
    "broker_connections",
    "data_providers",
    "audit_events",
    "system_config",
}

CORE_ACCOUNTING_TABLES = {
    "portfolios",
    "accounts",
    "asset_categories",
    "financial_instruments",
    "instrument_identifiers",
    "transactions",
    "transaction_entries",
    "transaction_fees",
    "corporate_actions",
    "corporate_action_applications",
    "dividend_records",
    "cash_balances",
    "position_snapshots",
    "price_history",
    "currency_exchange_rates",
    "portfolio_valuations",
    "external_imports",
    "import_records",
    "reconciliation_records",
}

TAX_LOT_TABLES = {
    "tax_lot_rebuild_runs",
    "tax_lots",
    "tax_lot_disposals",
    "tax_lot_evidence",
}

MARKET_DATA_PROVIDER_TABLES = {
    "market_data_provider_credentials",
    "market_data_probe_reservations",
    "market_data_sync_runs",
    "provider_instrument_mappings",
    "market_data_parquet_catalog",
}

AI_CORE_TABLES = {
    "llm_provider_configs",
    "research_runs",
    "evidence_ledger",
    "research_memory",
    "specialist_node_runs",
    "reviewer_verdicts",
}


async def test_alembic_upgrade_downgrade_cycle(db_engine: AsyncEngine) -> None:
    _run_alembic("downgrade", "base")
    async with db_engine.connect() as conn:
        tables = (
            await conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename != 'alembic_version'")
            )
        ).scalars().all()
        assert tables == []

    # Verify Task 2 revision contains only the 7 foundation tables.
    _run_alembic("upgrade", "0001_initial_foundation")
    async with db_engine.connect() as conn:
        tables_0001 = set(
            (
                await conn.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename != 'alembic_version'")
                )
            ).scalars().all()
        )
        assert tables_0001 == FOUNDATION_TABLES

    # Verify Task 3.2 revision adds exact 19 core tables (no deferred tax_lots tables).
    _run_alembic("upgrade", "head")
    async with db_engine.connect() as conn:
        tables_head = set(
            (
                await conn.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename != 'alembic_version'")
                )
            ).scalars().all()
        )
        assert (
            tables_head
            == FOUNDATION_TABLES
            | CORE_ACCOUNTING_TABLES
            | TAX_LOT_TABLES
            | MARKET_DATA_PROVIDER_TABLES
            | AI_CORE_TABLES
        )
        provider_count = (await conn.execute(text("SELECT count(*) FROM data_providers"))).scalar_one()
        assert provider_count == 12
        cat_count = (await conn.execute(text("SELECT count(*) FROM asset_categories"))).scalar_one()
        assert cat_count == 8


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
