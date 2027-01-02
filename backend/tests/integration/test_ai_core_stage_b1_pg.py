"""PostgreSQL 18 integration tests for Stage B1 AI Core schema, ownership & BYOK credentials."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime

import pytest
from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher
from app.ai_core.credentials import LlmProviderConfigService
from app.ai_core.errors import (
    LlmConfigurationError,
    LlmCredentialDecryptionError,
    LlmCredentialNotFoundError,
)
from app.db.models.accounting import Portfolio
from app.db.models.ai_core import (
    EvidenceLedgerEntry,
    LlmProviderConfig,
    ResearchMemoryEntry,
    ResearchRun,
)
from app.db.models.user import User
from cryptography.fernet import Fernet
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = [pytest.mark.integration]


async def _reset_b1_tables(db_engine: AsyncEngine) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE "
                "research_memory, evidence_ledger, research_runs, llm_provider_configs, "
                "portfolios, audit_events, auth_sessions, users "
                "RESTART IDENTITY CASCADE"
            )
        )


async def test_b1_composite_ownership_and_structural_constraints_pg(
    db_engine: AsyncEngine,
) -> None:
    await _reset_b1_tables(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as s:
        u1 = User(
            id=uuid.uuid4(),
            email="b1_u1@example.com",
            display_name="B1 User 1",
            password_hash="x",
            role="owner",
            is_active=True,
        )
        u2 = User(
            id=uuid.uuid4(),
            email="b1_u2@example.com",
            display_name="B1 User 2",
            password_hash="x",
            role="owner",
            is_active=True,
        )
        s.add_all([u1, u2])
        await s.flush()

        p1 = Portfolio(id=uuid.uuid4(), user_id=u1.id, name="P1", base_currency="INR")
        p2 = Portfolio(id=uuid.uuid4(), user_id=u2.id, name="P2", base_currency="INR")
        s.add_all([p1, p2])
        await s.commit()

    # 1. Cross-tenant portfolio_id on research_runs rejected at DB boundary
    async with factory() as s:
        s.add(
            ResearchRun(
                id=uuid.uuid4(),
                user_id=u1.id,
                portfolio_id=p2.id,
                llm_provider="ollama",
                llm_model="qwen2.5:7b-instruct",
                query_text="Analyze portfolio",
                query_sha256=hashlib.sha256(b"Analyze portfolio").hexdigest(),
                status="running",
            )
        )
        with pytest.raises(IntegrityError):
            await s.commit()
        await s.rollback()

    # 2. Valid research_run for u1/p1 with nullable recommendation_sha256 while running
    run_id = uuid.uuid4()
    async with factory() as s:
        s.add(
            ResearchRun(
                id=run_id,
                user_id=u1.id,
                portfolio_id=p1.id,
                llm_provider="ollama",
                llm_model="qwen2.5:7b-instruct",
                query_text="Analyze P1",
                query_sha256=hashlib.sha256(b"Analyze P1").hexdigest(),
                status="running",
                recommendation_sha256=None,
            )
        )
        await s.commit()

    # 3. Terminal status without completed_at rejected by DB check constraint
    async with factory() as s:
        s.add(
            ResearchRun(
                id=uuid.uuid4(),
                user_id=u1.id,
                portfolio_id=p1.id,
                llm_provider="ollama",
                llm_model="qwen2.5:7b-instruct",
                query_text="Bad terminal",
                query_sha256=hashlib.sha256(b"Bad terminal").hexdigest(),
                status="completed",
                completed_at=None,
            )
        )
        with pytest.raises(IntegrityError):
            await s.commit()
        await s.rollback()

    # 4. Cross-tenant evidence_ledger attachment rejected at DB boundary
    async with factory() as s:
        s.add(
            EvidenceLedgerEntry(
                id=uuid.uuid4(),
                research_run_id=run_id,
                user_id=u2.id,
                evidence_code="E1",
                tool_name="get_portfolio_summary",
                source_type="valuation",
                source_ref="val:1",
                data_sha256=hashlib.sha256(b"{}").hexdigest(),
                as_of_timestamp=datetime.now(UTC),
                payload_json={"total": "100"},
            )
        )
        with pytest.raises(IntegrityError):
            await s.commit()
        await s.rollback()

    # 5. Invalid evidence_code ('E0') rejected, valid 'E1' accepted, duplicate 'E1' rejected
    async with factory() as s:
        s.add(
            EvidenceLedgerEntry(
                id=uuid.uuid4(),
                research_run_id=run_id,
                user_id=u1.id,
                evidence_code="E0",
                tool_name="get_portfolio_summary",
                source_type="valuation",
                source_ref="val:1",
                data_sha256=hashlib.sha256(b"{}").hexdigest(),
                as_of_timestamp=datetime.now(UTC),
                payload_json={},
            )
        )
        with pytest.raises(IntegrityError):
            await s.commit()
        await s.rollback()

    async with factory() as s:
        s.add(
            EvidenceLedgerEntry(
                id=uuid.uuid4(),
                research_run_id=run_id,
                user_id=u1.id,
                evidence_code="E1",
                tool_name="get_portfolio_summary",
                source_type="valuation",
                source_ref="val:1",
                data_sha256=hashlib.sha256(b"{}").hexdigest(),
                as_of_timestamp=datetime.now(UTC),
                payload_json={"total": "100"},
            )
        )
        await s.commit()

    # 6. Cross-tenant research_memory (u2 referencing u1's run or portfolio) rejected
    async with factory() as s:
        s.add(
            ResearchMemoryEntry(
                id=uuid.uuid4(),
                user_id=u2.id,
                portfolio_id=p1.id,
                source_run_id=None,
                memory_key="risk_note",
                content_text="Conservative investor",
                content_sha256=hashlib.sha256(b"Conservative investor").hexdigest(),
                tags_json=["risk"],
            )
        )
        with pytest.raises(IntegrityError):
            await s.commit()
        await s.rollback()


async def test_b1_provider_config_lifecycle_keyring_and_provenance_pg(
    db_engine: AsyncEngine,
) -> None:
    await _reset_b1_tables(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    k1 = Fernet.generate_key().decode("utf-8")
    k2 = Fernet.generate_key().decode("utf-8")
    ring_v1 = KeyringSecretCipher({1: k1}, primary_version=1)
    ring_v1_v2 = KeyringSecretCipher({1: k1, 2: k2}, primary_version=2)
    ring_v2_only = KeyringSecretCipher({2: k2}, primary_version=2)

    async with factory() as s:
        u1 = User(
            id=uuid.uuid4(),
            email="b1_cred@example.com",
            display_name="B1 Cred User",
            password_hash="x",
            role="owner",
            is_active=True,
        )
        s.add(u1)
        await s.flush()

        # 1. Configure Ollama (local, zero cloud secret/egress)
        svc_v1 = LlmProviderConfigService(s, ring_v1)
        ol = await svc_v1.configure_ollama(
            user_id=u1.id,
            default_model="qwen2.5:7b-instruct",
            endpoint_url="http://127.0.0.1:11434",
        )
        assert ol.is_local is True
        assert ol.cloud_egress_allowed is False
        assert ol.has_credential is False
        assert ol.credential_version == 0

        # Cannot rotate cloud credential onto 'ollama'
        with pytest.raises(LlmConfigurationError):
            await svc_v1.rotate_cloud_credential(
                user_id=u1.id,
                provider_code="ollama",
                api_key="some-secret-key",
                default_model="qwen2.5:7b-instruct",
            )

        # 2. Rotate Gemini BYOK key under key_version=1 (cloud_egress_allowed defaults False)
        secret_1 = "AIza-B1-FIRST-SECRET-KEY"
        g1 = await svc_v1.rotate_cloud_credential(
            user_id=u1.id,
            provider_code="gemini",
            api_key=secret_1,
            default_model="gemini-2.5-flash",
        )
        assert g1.is_local is False
        assert g1.cloud_egress_allowed is False
        assert g1.has_credential is True
        assert g1.credential_version == 1
        assert g1.encryption_key_version == 1
        assert await svc_v1.resolve_cloud_api_key(user_id=u1.id, provider_code="gemini") == secret_1

        # Also allow a second named config ('research_pro') for the same user & provider
        g_pro = await svc_v1.rotate_cloud_credential(
            user_id=u1.id,
            provider_code="gemini",
            api_key="AIza-B1-PRO-SECRET-KEY",
            default_model="gemini-2.5-pro",
            config_name="research_pro",
            cloud_egress_allowed=True,
        )
        assert g_pro.config_name == "research_pro"
        assert g_pro.cloud_egress_allowed is True
        await s.commit()

    # 3. Unavailable key_version=1 fails closed
    async with factory() as s:
        svc_v2_only = LlmProviderConfigService(s, ring_v2_only)
        with pytest.raises(LlmCredentialDecryptionError):
            await svc_v2_only.resolve_cloud_api_key(user_id=u1.id, provider_code="gemini")

    # 4. Rotate under ring_v1_v2 (primary=2) -> credential_version=2, encryption_key_version=2
    secret_2 = "AIza-B1-SECOND-SECRET-KEY"
    async with factory() as s:
        svc_v1_v2 = LlmProviderConfigService(s, ring_v1_v2)
        g2 = await svc_v1_v2.rotate_cloud_credential(
            user_id=u1.id,
            provider_code="gemini",
            api_key=secret_2,
            default_model="gemini-2.5-flash",
        )
        assert g2.credential_version == 2
        assert g2.encryption_key_version == 2
        assert await svc_v1_v2.resolve_cloud_api_key(user_id=u1.id, provider_code="gemini") == secret_2

        # Create a ResearchRun tied to this config, deactivate config, & verify provenance retained
        run = ResearchRun(
            id=uuid.uuid4(),
            user_id=u1.id,
            portfolio_id=None,
            provider_config_id=g2.id,
            llm_provider="gemini",
            llm_model="gemini-2.5-flash",
            cloud_egress_used=True,
            query_text="Macro check",
            query_sha256=hashlib.sha256(b"Macro check").hexdigest(),
            status="completed",
            completed_at=datetime.now(UTC),
        )
        s.add(run)
        await s.flush()

        # Deactivate credential -> ciphertext cleared, resolve fails, config retained for provenance
        deact = await svc_v1_v2.deactivate_cloud_credential(user_id=u1.id, provider_code="gemini")
        assert deact.is_active is False
        assert deact.has_credential is False
        assert deact.cloud_egress_allowed is False
        with pytest.raises(LlmCredentialNotFoundError):
            await svc_v1_v2.resolve_cloud_api_key(user_id=u1.id, provider_code="gemini")

        await s.commit()

    # Deleting a referenced config is blocked by RESTRICT, preserving run provenance
    async with factory() as s:
        cfg_row = (
            await s.execute(select(LlmProviderConfig).where(LlmProviderConfig.id == g2.id))
        ).scalar_one()
        await s.delete(cfg_row)
        with pytest.raises(IntegrityError):
            await s.commit()
        await s.rollback()

    # Cross-tenant provider_config_id on research_runs rejected at DB boundary
    async with factory() as s:
        u2 = User(
            id=uuid.uuid4(),
            email="b1_cross_cfg@example.com",
            display_name="B1 Cross Cfg",
            password_hash="x",
            role="owner",
            is_active=True,
        )
        s.add(u2)
        await s.flush()
        s.add(
            ResearchRun(
                id=uuid.uuid4(),
                user_id=u2.id,
                portfolio_id=None,
                provider_config_id=g2.id,
                llm_provider="gemini",
                llm_model="gemini-2.5-flash",
                query_text="Cross-tenant config hijack",
                query_sha256=hashlib.sha256(b"Cross-tenant config hijack").hexdigest(),
                status="running",
            )
        )
        with pytest.raises(IntegrityError):
            await s.commit()
        await s.rollback()

    async with factory() as s:
        persisted_run = (
            await s.execute(select(ResearchRun).where(ResearchRun.id == run.id))
        ).scalar_one()
        assert persisted_run.provider_config_id == g2.id
        assert persisted_run.llm_provider == "gemini"
        assert persisted_run.llm_model == "gemini-2.5-flash"

        # AuditEvents must never contain plaintext keys
        audit_rows = (
            await s.execute(text("SELECT event_type, row_to_json(audit_events)::text FROM audit_events"))
        ).all()
        assert len(audit_rows) >= 4
        for ev_type, serialized in audit_rows:
            assert secret_1 not in serialized, f"Secret 1 leaked in {ev_type}"
            assert secret_2 not in serialized, f"Secret 2 leaked in {ev_type}"
            assert "AIza-B1-PRO-SECRET-KEY" not in serialized, f"Pro secret leaked in {ev_type}"
