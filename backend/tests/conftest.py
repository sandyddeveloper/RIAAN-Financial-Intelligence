"""Shared pytest fixtures for unit and local PostgreSQL integration tests."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.config.settings import Settings
from app.core.rate_limit import rate_limiter
from app.db.session import dispose_db, get_db_session
from app.main import create_app
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

TEST_JWT_SECRET = "test-jwt-secret-key-at-least-32-chars-long-for-riaan-wealth"
TEST_FERNET_KEY = Fernet.generate_key().decode("utf-8")
DEFAULT_TEST_DB_URL = os.environ.get(
    "RIAAN_TEST_DATABASE_URL",
    "postgresql+asyncpg://riaan_app:riaan_test_pw_local_only@127.0.0.1:5432/riaan_wealth",
)


def make_test_settings(**overrides) -> Settings:
    """Build isolated Settings object without reading host .env files."""
    base = {
        "env": "testing",
        "jwt_secret_key": TEST_JWT_SECRET,
        "encryption_master_key": TEST_FERNET_KEY,
        "database_url": DEFAULT_TEST_DB_URL,
        "allowed_hosts": "localhost,127.0.0.1,::1,testserver",
        "cookie_secure": False,
        "rate_limit_enabled": False,
        "log_json": False,
        "redis_enabled": False,
        "db_pool_size": 2,
        "db_max_overflow": 2,
        "_env_file": None,
    }
    base.update(overrides)
    return Settings(**base)


@pytest.fixture(autouse=True)
def _reset_rate_limiter() -> None:
    rate_limiter.reset()


@pytest.fixture
def test_settings() -> Settings:
    return make_test_settings()


@pytest_asyncio.fixture
async def db_engine(test_settings: Settings) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        test_settings.database_url,
        pool_size=2,
        max_overflow=2,
        pool_pre_ping=True,
    )
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """Provide an isolated session against local PostgreSQL; resets mutable tables before each test."""
    async with db_engine.begin() as conn:
        # Clear mutable test tables while keeping seeded data_providers & system_config intact.
        # audit_events has an append-only trigger, so TRUNCATE is used ONLY in the test fixture reset.
        await conn.execute(
            text(
                "TRUNCATE TABLE audit_events, auth_sessions, broker_connections, "
                "user_settings, users RESTART IDENTITY CASCADE"
            )
        )
        await conn.execute(
            text("DELETE FROM system_config WHERE key NOT IN ('autonomy_mode', 'default_base_currency', 'schema_phase')")
        )
        await conn.execute(
            text("UPDATE data_providers SET is_enabled = (category IN ('free', 'manual_import', 'unofficial'))")
        )

    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        yield session


@pytest_asyncio.fixture
async def client(test_settings: Settings, db_engine: AsyncEngine) -> AsyncIterator[AsyncClient]:
    """HTTPX AsyncClient bound directly to FastAPI app with local PostgreSQL."""
    # Reset mutable tables before test.
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE audit_events, auth_sessions, broker_connections, "
                "user_settings, users RESTART IDENTITY CASCADE"
            )
        )
        await conn.execute(
            text("DELETE FROM system_config WHERE key NOT IN ('autonomy_mode', 'default_base_currency', 'schema_phase')")
        )
        await conn.execute(
            text("UPDATE data_providers SET is_enabled = (category IN ('free', 'manual_import', 'unofficial'))")
        )

    app = create_app(test_settings)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)

    async def _override_db() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db_session] = _override_db

    # Ensure readiness endpoint checks this engine too.
    from app.db import session as db_session_mod

    db_session_mod._engine = db_engine
    db_session_mod._session_factory = factory

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

    await dispose_db()
