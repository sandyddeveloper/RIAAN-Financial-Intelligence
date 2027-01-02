"""Unit tests for Stage B4: Schemas, SSE terminal channel, SSRF/DNS-rebinding, & hashing."""

from __future__ import annotations

import socket
import uuid

import httpx
import pytest
from app.ai_core.errors import LlmResponseValidationError, LlmSsrfBlockedError
from app.ai_core.llm.base import LlmMessage, LlmRequest
from app.ai_core.llm.cloud import OpenAICompatibleAdapter
from app.ai_core.llm.ollama import OllamaAdapter, validate_and_resolve_loopback
from app.ai_core.orchestrator import (
    MAX_OUTPUT_CHARS,
    NON_TERMINAL_QUEUE_SIZE,
    RunStreamChannel,
    _parse_claims,
    canonical_recommendation_json,
    compute_recommendation_sha256,
)
from app.ai_core.schemas import (
    ConfigureOllamaRequest,
    CreateResearchRunRequest,
    RotateCloudCredentialRequest,
    validate_configured_endpoint_url,
)
from app.config.settings import Settings
from cryptography.fernet import Fernet
from pydantic import ValidationError


def _test_settings() -> Settings:
    return Settings(
        encryption_master_key=Fernet.generate_key().decode(),
        jwt_secret_key="b" * 32,
        ollama_base_url="http://localhost:11434",
        ollama_allow_non_loopback=False,
    )


def test_strict_schemas_reject_extra_fields_and_wildcards() -> None:
    with pytest.raises(ValidationError):
        CreateResearchRunRequest(query_text="Analyze holdings", unknown_field="nope")  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        CreateResearchRunRequest(query_text="   ")

    with pytest.raises(ValidationError):
        CreateResearchRunRequest(query_text="Analyze holdings", allowed_tools=["*"])

    with pytest.raises(ValidationError):
        ConfigureOllamaRequest(default_model="qwen2.5", extra_param=True)  # type: ignore[call-arg]

    # BYOK api_key max_length=512
    assert (
        RotateCloudCredentialRequest(
            api_key="k" * 512, default_model="gemini-2.5-flash"
        ).api_key
        == "k" * 512
    )
    with pytest.raises(ValidationError):
        RotateCloudCredentialRequest(api_key="k" * 513, default_model="gemini-2.5-flash")


def test_canonical_recommendation_hashing_determinism_and_bounds() -> None:
    p1 = {"summary": "Holdings steady.", "recommendations": [], "claims": [], "limitations": []}
    p2 = {"limitations": [], "claims": [], "recommendations": [], "summary": "Holdings steady."}
    assert canonical_recommendation_json(p1) == canonical_recommendation_json(p2)
    h1 = compute_recommendation_sha256(p1)
    assert len(h1) == 64
    assert h1 == compute_recommendation_sha256(p2)

    oversized = {
        "summary": "x" * (MAX_OUTPUT_CHARS + 100),
        "recommendations": [],
        "claims": [],
        "limitations": [],
    }
    with pytest.raises(LlmResponseValidationError):
        compute_recommendation_sha256(oversized)


@pytest.mark.asyncio
async def test_sse_full_queue_preserves_terminal_event() -> None:
    channel = RunStreamChannel(max_non_terminal=NON_TERMINAL_QUEUE_SIZE)
    for i in range(NON_TERMINAL_QUEUE_SIZE + 5):
        channel.emit_non_terminal({"event": "progress", "data": {"seq": i}})

    channel.emit_terminal({"event": "completed", "data": {"status": "completed"}})

    async def _not_disconnected() -> bool:
        return False

    events = [
        evt
        async for evt in channel.iter_events(
            is_disconnected=_not_disconnected, poll_interval=0.05
        )
    ]
    assert events[-1] == {"event": "completed", "data": {"status": "completed"}}
    # Oldest 5 non-terminal events were evicted; newest 32 remain before terminal.
    assert len(events) == NON_TERMINAL_QUEUE_SIZE + 1
    assert events[0]["data"]["seq"] == 5


@pytest.mark.asyncio
async def test_sse_client_disconnect_takes_precedence_over_terminal_delivery() -> None:
    channel = RunStreamChannel()
    channel.emit_terminal({"event": "completed", "data": {"status": "completed"}})

    async def _disconnected() -> bool:
        return True

    events = [
        evt
        async for evt in channel.iter_events(
            is_disconnected=_disconnected, poll_interval=0.05
        )
    ]
    assert events == []


def test_mixed_public_private_and_loopback_dns_rejected() -> None:
    def _mixed_loopback_and_private(_host: str, _port: int) -> list[tuple]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 11434)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 11434)),
        ]

    with pytest.raises(LlmSsrfBlockedError):
        validate_and_resolve_loopback(
            "http://localhost:11434", dns_resolver=_mixed_loopback_and_private
        )


@pytest.mark.asyncio
async def test_ollama_redirect_to_unvalidated_destination_blocked() -> None:
    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"Location": "http://169.254.169.254/latest/meta-data/"},
        )

    adapter = OllamaAdapter(
        settings=_test_settings(),
        transport=httpx.MockTransport(_handler),
        dns_resolver=lambda _h, _p: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 11434))
        ],
    )
    req = LlmRequest(
        messages=(LlmMessage(role="user", content="Hello"),),
        model="qwen2.5",
    )
    with pytest.raises(LlmSsrfBlockedError):
        await adapter.generate(req)


def test_openai_compatible_endpoint_ssrf_policy() -> None:
    # HTTP rejected
    with pytest.raises(LlmSsrfBlockedError):
        validate_configured_endpoint_url(
            provider_code="openai_compatible",
            endpoint_url="http://api.example.com/v1",
        )
    # Embedded credentials rejected
    with pytest.raises(LlmSsrfBlockedError):
        validate_configured_endpoint_url(
            provider_code="openai_compatible",
            endpoint_url="https://user:pass@api.example.com/v1",
        )
    # Private/metadata IP literal rejected
    with pytest.raises(LlmSsrfBlockedError):
        validate_configured_endpoint_url(
            provider_code="openai_compatible",
            endpoint_url="https://169.254.169.254/v1",
        )
    with pytest.raises(LlmSsrfBlockedError):
        validate_configured_endpoint_url(
            provider_code="openai_compatible",
            endpoint_url="https://127.0.0.1/v1",
        )
    # Valid HTTPS public host accepted
    assert (
        validate_configured_endpoint_url(
            provider_code="openai_compatible",
            endpoint_url="https://api.example.com/v1/",
        )
        == "https://api.example.com/v1"
    )


@pytest.mark.asyncio
async def test_openai_compatible_mixed_dns_and_redirect_blocked() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher

    fake_db = MagicMock()
    fake_db.execute = AsyncMock()
    keyring = KeyringSecretCipher({1: Fernet.generate_key().decode()}, primary_version=1)
    settings = _test_settings()

    # Mixed public + private DNS answer must be rejected at connection time
    def _mixed_dns(_host: str, _port: int, **_kwargs: object) -> list[tuple]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443)),
        ]

    adapter = OpenAICompatibleAdapter(
        endpoint_url="https://llm.example.com/v1",
        db=fake_db,
        settings=settings,
        keyring=keyring,
        user_id=uuid.uuid4(),
        dns_resolver=_mixed_dns,
    )
    with pytest.raises(Exception) as exc_info:
        await adapter._http.post_json("https://llm.example.com/v1/chat/completions", json_body={})
    assert "non-public" in str(exc_info.value).lower()

    # Redirect attempt must be blocked
    def _redirect_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(307, headers={"Location": "https://10.0.0.1/steal"})

    adapter_redir = OpenAICompatibleAdapter(
        endpoint_url="https://llm.example.com/v1",
        db=fake_db,
        settings=settings,
        keyring=keyring,
        user_id=uuid.uuid4(),
        transport=httpx.MockTransport(_redirect_handler),
        dns_resolver=lambda _h, _p, **_kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ],
    )
    with pytest.raises(Exception) as redir_exc:
        await adapter_redir._http.post_json(
            "https://llm.example.com/v1/chat/completions", json_body={}
        )
    assert "redirect" in str(redir_exc.value).lower()


def test_parse_claims_handles_valid_and_malformed() -> None:
    valid, bad = _parse_claims(
        [
            {
                "claim_text": "Portfolio value is INR 150000",
                "value": "150000",
                "unit": "INR",
                "evidence_refs": ["E1"],
                "field_path": "valuation.total_market_value",
            }
        ]
    )
    assert len(valid) == 1
    assert not bad

    valid2, bad2 = _parse_claims([{"claim_text": "Bad", "value": "not_a_num", "evidence_refs": ["E1"]}])
    assert len(valid2) == 0
    assert bad2


def test_context_accounting_includes_tool_defs_and_serialized_overhead() -> None:
    import json
    from unittest.mock import MagicMock

    from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher
    from app.ai_core.orchestrator import MAX_CONTEXT_CHARS, ResearchOrchestrator

    orch = ResearchOrchestrator(
        session_factory=MagicMock(),
        settings=_test_settings(),
        keyring=KeyringSecretCipher({1: Fernet.generate_key().decode()}, primary_version=1),
    )
    tool_defs = json.dumps([{"name": "get_portfolio_holdings", "description": "Read holdings."}])
    oversized_tool_output = {"output": "x" * MAX_CONTEXT_CHARS}
    req = orch._build_bounded_request(
        query_text="Summarize holdings",
        model="qwen2.5",
        tool_defs_summary=tool_defs,
        skill_blocks=["skill block"],
        memory_blocks=["memory block"],
        tool_outputs=[oversized_tool_output, {"output": "small_ok"}],
        schema=None,
    )
    serialized = json.dumps(req.to_ordered_messages(), ensure_ascii=False, separators=(",", ":"))
    assert len(serialized) <= MAX_CONTEXT_CHARS
    assert len(req.tool_outputs) == 1
    assert req.tool_outputs[0]["output"] == "small_ok"


@pytest.mark.asyncio
async def test_sse_emits_periodic_heartbeat_and_terminal_event() -> None:
    import asyncio

    channel = RunStreamChannel()

    async def _not_disconnected() -> bool:
        return False

    async def _emit_later() -> None:
        await asyncio.sleep(0.12)
        channel.emit_terminal({"event": "completed", "data": {"status": "completed"}})

    emitter = asyncio.create_task(_emit_later())
    events = [
        evt
        async for evt in channel.iter_events(
            is_disconnected=_not_disconnected,
            poll_interval=0.03,
            heartbeat_interval=0.04,
        )
    ]
    await emitter
    assert any(e["event"] == "heartbeat" for e in events)
    assert events[-1] == {"event": "completed", "data": {"status": "completed"}}


