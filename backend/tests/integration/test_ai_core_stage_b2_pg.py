"""PostgreSQL 18 integration tests for Stage B2: CloudEgressGate, BYOK adapters, PII scrubbing, & non-mutation."""

from __future__ import annotations

import logging
import socket
import uuid
from typing import Any

import httpx
import pytest
from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher
from app.ai_core.credentials import LlmProviderConfigService
from app.ai_core.errors import CloudEgressBlockedError, LlmSsrfBlockedError
from app.ai_core.llm import (
    AnthropicAdapter,
    GeminiAdapter,
    LlmMessage,
    LlmRequest,
    OllamaAdapter,
    OpenAICompatibleAdapter,
)
from app.db.models.accounting import (
    Portfolio,
    PortfolioValuation,
    PriceHistory,
    TaxLot,
    Transaction,
)
from app.db.models.ai_core import LlmProviderConfig
from app.db.models.user import User
from cryptography.fernet import Fernet
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import make_test_settings

pytestmark = [pytest.mark.integration]


def _public_dns(host: str, port: int, **_: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def _loopback_dns(host: str, port: int, **_: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]


async def _reset_b2_tables(db_engine: AsyncEngine) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE "
                "research_memory, evidence_ledger, research_runs, llm_provider_configs, "
                "portfolio_valuations, tax_lots, transactions, price_history, "
                "portfolios, audit_events, auth_sessions, users "
                "RESTART IDENTITY CASCADE"
            )
        )


async def _snapshot_phase_a_tables(session: AsyncSession) -> dict[str, list[Any]]:
    return {
        "transactions": list((await session.execute(select(Transaction.id))).scalars().all()),
        "tax_lots": list((await session.execute(select(TaxLot.id))).scalars().all()),
        "valuations": list((await session.execute(select(PortfolioValuation.id))).scalars().all()),
        "prices": list((await session.execute(select(PriceHistory.id))).scalars().all()),
        "portfolios": list((await session.execute(select(Portfolio.id))).scalars().all()),
    }


async def test_b2_dual_egress_gate_ownership_retry_revocation_and_scrubbing_pg(
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _reset_b2_tables(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    k1 = Fernet.generate_key().decode("utf-8")
    keyring = KeyringSecretCipher({1: k1}, primary_version=1)

    gemini_secret = "AIzaSyB2TestGeminiKey1234567890"
    anthropic_secret = "sk-ant-api03-B2TestAnthropicKey12345"
    openai_secret = "sk-B2TestOpenAICompatKey1234567890"

    async with factory() as s:
        u1 = User(
            id=uuid.uuid4(),
            email="b2_u1@example.com",
            display_name="B2 U1",
            password_hash="x",
            role="owner",
            is_active=True,
        )
        u2 = User(
            id=uuid.uuid4(),
            email="b2_u2@example.com",
            display_name="B2 U2",
            password_hash="x",
            role="owner",
            is_active=True,
        )
        s.add_all([u1, u2])
        await s.flush()

        cred_svc = LlmProviderConfigService(s, keyring)
        cfg_gem = await cred_svc.rotate_cloud_credential(
            user_id=u1.id,
            provider_code="gemini",
            api_key=gemini_secret,
            default_model="gemini-2.5-flash",
            cloud_egress_allowed=False,
        )
        cfg_ant = await cred_svc.rotate_cloud_credential(
            user_id=u1.id,
            provider_code="anthropic",
            api_key=anthropic_secret,
            default_model="claude-3-5-sonnet-latest",
            cloud_egress_allowed=True,
        )
        cfg_oai = await cred_svc.rotate_cloud_credential(
            user_id=u1.id,
            provider_code="openai_compatible",
            api_key=openai_secret,
            default_model="gpt-4o-mini",
            endpoint_url="https://llm.custom.example/v1",
            cloud_egress_allowed=True,
        )
        await s.commit()
        baseline = await _snapshot_phase_a_tables(s)

    transport_calls: list[dict[str, Any]] = []

    def cloud_handler(req: httpx.Request) -> httpx.Response:
        transport_calls.append(
            {
                "url": str(req.url),
                "headers": dict(req.headers),
                "body": req.content.decode("utf-8"),
            }
        )
        if "93.184.216.34" in str(req.url):
            host = req.headers.get("host", "")
            if "googleapis" in host:
                return httpx.Response(
                    200,
                    json={
                        "candidates": [
                            {
                                "content": {"parts": [{"text": '{"summary":"ok"}'}]},
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15},
                    },
                )
            if "anthropic" in host:
                return httpx.Response(
                    200,
                    json={
                        "model": "claude-3-5-sonnet-latest",
                        "content": [{"type": "text", "text": "Clean summary"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 12, "output_tokens": 6},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "model": "gpt-4o-mini",
                    "choices": [{"message": {"content": "OpenAI ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
                },
            )
        return httpx.Response(400)

    pii_req = LlmRequest(
        messages=(
            LlmMessage(role="system", content="System PAN ABCDE1234F"),
            LlmMessage(role="user", content="My Aadhaar is 2345-6789-0123 and UPI riaan@okicici"),
        ),
        model="",
        tool_outputs=({"folio": "91029384/12", "note": "IFSC HDFC0001234"},),
        memory_context=("Folio No: 91029384/12",),
        evidence_context=({"boid": "IN30012345678901", "val": "100"},),
        skill_context=("Skill Account No: 1234-5678-9012",),
        conversation_history=(LlmMessage(role="assistant", content="Card 4111-1111-1111-1111"),),
    )

    with caplog.at_level(logging.INFO):
        # 1. Global cloud_llm_egress_enabled=False blocks Anthropic even though user opted in -> 0 HTTP calls
        settings_off = make_test_settings(cloud_llm_egress_enabled=False)
        async with factory() as s:
            ant_off = AnthropicAdapter(
                db=s,
                settings=settings_off,
                keyring=keyring,
                user_id=u1.id,
                transport=httpx.MockTransport(cloud_handler),
                dns_resolver=_public_dns,
            )
            with pytest.raises(CloudEgressBlockedError):
                await ant_off.generate(pii_req)
        assert len(transport_calls) == 0

        # 2. Global=True, User cloud_egress_allowed=False (Gemini) -> 0 HTTP calls
        settings_on = make_test_settings(cloud_llm_egress_enabled=True)
        async with factory() as s:
            gem_off = GeminiAdapter(
                db=s,
                settings=settings_on,
                keyring=keyring,
                user_id=u1.id,
                transport=httpx.MockTransport(cloud_handler),
                dns_resolver=_public_dns,
            )
            with pytest.raises(CloudEgressBlockedError):
                await gem_off.generate(pii_req)
        assert len(transport_calls) == 0

        # 3. Cross-tenant config_id (u2 trying u1's cfg_ant.id) -> 0 HTTP calls
        async with factory() as s:
            cross_ant = AnthropicAdapter(
                db=s,
                settings=settings_on,
                keyring=keyring,
                user_id=u2.id,
                config_id=cfg_ant.id,
                transport=httpx.MockTransport(cloud_handler),
                dns_resolver=_public_dns,
            )
            with pytest.raises(CloudEgressBlockedError):
                await cross_ant.generate(pii_req)
        assert len(transport_calls) == 0

        # 4. Both gates True: Anthropic & OpenAI-compatible transmit ONLY scrubbed serialized bytes
        async with factory() as s:
            ant_on = AnthropicAdapter(
                db=s,
                settings=settings_on,
                keyring=keyring,
                user_id=u1.id,
                transport=httpx.MockTransport(cloud_handler),
                dns_resolver=_public_dns,
            )
            r_ant = await ant_on.generate(pii_req)
            assert r_ant.cloud_egress_used is True
            assert r_ant.egress_scrubbed is True
            assert r_ant.content_text == "Clean summary"

            oai_on = OpenAICompatibleAdapter(
                endpoint_url="https://llm.custom.example/v1",
                db=s,
                settings=settings_on,
                keyring=keyring,
                user_id=u1.id,
                config_id=cfg_oai.id,
                transport=httpx.MockTransport(cloud_handler),
                dns_resolver=_public_dns,
            )
            r_oai = await oai_on.generate(pii_req)
            assert r_oai.content_text == "OpenAI ok"

        assert len(transport_calls) == 2
        assert '"model":"claude-3-5-sonnet-latest"' in transport_calls[0]["body"]
        assert '"model":"gpt-4o-mini"' in transport_calls[1]["body"]
        for call in transport_calls:
            body_str = call["body"]
            for pii in (
                "ABCDE1234F",
                "2345-6789-0123",
                "riaan@okicici",
                "91029384/12",
                "HDFC0001234",
                "IN30012345678901",
                "1234-5678-9012",
                "4111-1111-1111-1111",
                gemini_secret,
                anthropic_secret,
                openai_secret,
            ):
                assert pii not in body_str, f"Unscrubbed {pii} found in outbound body!"

        # 5. Permission revoked between retry attempts blocks retry BEFORE HTTP client!
        attempt_counter = 0

        def retry_then_revoke_handler(req: httpx.Request) -> httpx.Response:
            nonlocal attempt_counter
            attempt_counter += 1
            return httpx.Response(429, headers={"Retry-After": "0"})

        async with factory() as s:
            # Enable Gemini for u1, then revoke inside a monkeypatched sleep or between attempts
            row = (
                await s.execute(select(LlmProviderConfig).where(LlmProviderConfig.id == cfg_gem.id))
            ).scalar_one()
            row.cloud_egress_allowed = True
            await s.commit()

            gem_retry = GeminiAdapter(
                db=s,
                settings=settings_on,
                keyring=keyring,
                user_id=u1.id,
                transport=httpx.MockTransport(retry_then_revoke_handler),
                dns_resolver=_public_dns,
                max_attempts=2,
            )
            orig_auth = gem_retry._gate.authorize_and_prepare_body

            async def revoke_on_second_attempt(**kwargs: Any) -> Any:
                if attempt_counter == 1:
                    row_inner = (
                        await s.execute(
                            select(LlmProviderConfig).where(LlmProviderConfig.id == cfg_gem.id)
                        )
                    ).scalar_one()
                    row_inner.cloud_egress_allowed = False
                    await s.commit()
                return await orig_auth(**kwargs)

            gem_retry._gate.authorize_and_prepare_body = revoke_on_second_attempt  # type: ignore[method-assign]
            with pytest.raises(CloudEgressBlockedError):
                await gem_retry.generate(LlmRequest(messages=(LlmMessage(role="user", content="Hi"),), model=""))
            assert attempt_counter == 1

        # 6. OpenAI-compatible rejects http:// URL
        async with factory() as s:
            with pytest.raises(LlmSsrfBlockedError):
                OpenAICompatibleAdapter(
                    endpoint_url="http://llm.custom.example/v1",
                    db=s,
                    settings=settings_on,
                    keyring=keyring,
                    user_id=u1.id,
                )

        # 7. Ollama local adapter runs with zero cloud egress
        ollama = OllamaAdapter(
            settings=settings_off,
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={"message": {"content": "Local OK"}, "done": True},
                )
            ),
            dns_resolver=_loopback_dns,
        )
        r_ol = await ollama.generate(LlmRequest(messages=(LlmMessage(role="user", content="Hi"),), model="qwen2.5:7b-instruct"))
        assert r_ol.cloud_egress_used is False
        assert r_ol.content_text == "Local OK"

    # Verify zero secrets in logs & Phase A tables untouched
    for secret in (gemini_secret, anthropic_secret, openai_secret):
        assert secret not in caplog.text

    async with factory() as s:
        assert await _snapshot_phase_a_tables(s) == baseline
