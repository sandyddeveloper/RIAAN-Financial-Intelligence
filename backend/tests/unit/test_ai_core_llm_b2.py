"""Offline unit tests for Stage B2: Secure POST, Ollama loopback/queue, PII scrubber, & normalization."""

from __future__ import annotations

import asyncio
import json
import socket
from typing import Any

import httpx
import pytest
from app.accounting.services.market_data_providers.errors import (
    ProviderDataValidationError,
    ProviderSsrfBlockedError,
)
from app.accounting.services.market_data_providers.http_client import (
    SecureProviderHttpClient,
)
from app.ai_core.errors import (
    LlmProviderTimeoutError,
    LlmResponseValidationError,
    LlmSsrfBlockedError,
    PiiEgressViolationError,
)
from app.ai_core.llm import (
    LlmMessage,
    LlmRequest,
    OllamaAdapter,
    SerializedOllamaQueue,
    scrub_outbound_payload,
    validate_and_resolve_loopback,
)
from tests.conftest import make_test_settings

pytestmark = [pytest.mark.unit]


def _public_dns(host: str, port: int, **_: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def _private_dns(host: str, port: int, **_: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]


def _loopback_dns(host: str, port: int, **_: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]


def _mixed_loopback_dns(host: str, port: int, **_: Any) -> list[Any]:
    return [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port)),
    ]


async def test_b2_secure_http_client_post_pinning_redirect_and_stream_cap() -> None:
    captured_urls: list[str] = []
    captured_hosts: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured_urls.append(str(req.url))
        captured_hosts.append(req.headers.get("host", ""))
        if req.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "https://evil.example/"})
        if req.url.path == "/huge":
            return httpx.Response(200, content=b"x" * 2048)
        return httpx.Response(200, json={"ok": True})

    client = SecureProviderHttpClient(
        allowed_hosts=frozenset({"api.example.com"}),
        transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    )
    out = await client.post_json(
        "https://api.example.com/v1/chat",
        content=b'{"hello":"world"}',
        max_response_bytes=1024,
    )
    assert out == {"ok": True}
    assert captured_urls == ["https://93.184.216.34/v1/chat"]
    assert captured_hosts == ["api.example.com"]

    with pytest.raises(ProviderSsrfBlockedError):
        await client.post_json("https://api.example.com/redirect", content=b"{}")

    with pytest.raises(ProviderDataValidationError, match="max_response_bytes"):
        await client.post_json(
            "https://api.example.com/huge",
            content=b"{}",
            max_response_bytes=512,
        )

    private_client = SecureProviderHttpClient(
        allowed_hosts=frozenset({"api.example.com"}),
        transport=httpx.MockTransport(handler),
        dns_resolver=_private_dns,
    )
    with pytest.raises(ProviderSsrfBlockedError):
        await private_client.post_json("https://api.example.com/v1/chat", content=b"{}")


def test_b2_ollama_loopback_dns_rejects_non_loopback_and_mixed() -> None:
    pinned_base, host_hdr, port, hostname = validate_and_resolve_loopback(
        "http://localhost:11434", dns_resolver=_loopback_dns
    )
    assert pinned_base == "http://127.0.0.1:11434"
    assert host_hdr == "localhost:11434"
    assert port == 11434
    assert hostname == "localhost"

    with pytest.raises(LlmSsrfBlockedError, match="non-loopback"):
        validate_and_resolve_loopback("http://localhost:11434", dns_resolver=_public_dns)

    with pytest.raises(LlmSsrfBlockedError, match="non-loopback"):
        validate_and_resolve_loopback("http://localhost:11434", dns_resolver=_mixed_loopback_dns)


async def test_b2_serialized_ollama_queue_concurrency_and_cancellation() -> None:
    queue = SerializedOllamaQueue(max_concurrency=1, queue_wait_timeout_seconds=2.0)
    in_flight = 0
    max_in_flight = 0

    async def worker(val: int) -> int:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.03)
            return val
        finally:
            in_flight -= 1

    results = await asyncio.gather(*(queue.run(lambda i=i: worker(i)) for i in range(4)))
    assert results == [0, 1, 2, 3]
    assert max_in_flight == 1

    # 1. Cancel WHILE WAITING -> must NOT release an unacquired permit!
    entered_first = asyncio.Event()
    release_first = asyncio.Event()

    async def hold_slot() -> str:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        entered_first.set()
        try:
            await release_first.wait()
            return "first-done"
        finally:
            in_flight -= 1

    t1 = asyncio.create_task(queue.run(hold_slot))
    await entered_first.wait()

    t_waiter = asyncio.create_task(queue.run(lambda: worker(99)))
    await asyncio.sleep(0.02)
    t_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_waiter

    # Start two more workers after releasing t1; max_in_flight must still stay == 1!
    release_first.set()
    assert await t1 == "first-done"
    max_in_flight = 0
    await asyncio.gather(queue.run(lambda: worker(1)), queue.run(lambda: worker(2)))
    assert max_in_flight == 1

    # 2. Cancel DURING INFERENCE -> MUST release the acquired permit!
    entered_cancel = asyncio.Event()

    async def cancel_during_infer() -> None:
        entered_cancel.set()
        await asyncio.sleep(10)

    t_inf = asyncio.create_task(queue.run(cancel_during_infer))
    await entered_cancel.wait()
    t_inf.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_inf

    # Semaphore must be free immediately for next caller
    assert await queue.run(lambda: worker(42)) == 42

    # 3. Queue wait timeout raises LlmProviderTimeoutError
    short_q = SerializedOllamaQueue(max_concurrency=1, queue_wait_timeout_seconds=0.05)
    hold_ev = asyncio.Event()
    rel_ev = asyncio.Event()

    async def blocker() -> None:
        hold_ev.set()
        await rel_ev.wait()

    tb = asyncio.create_task(short_q.run(blocker))
    await hold_ev.wait()
    with pytest.raises(LlmProviderTimeoutError):
        await short_q.run(lambda: worker(7))
    rel_ev.set()
    await tb


async def test_b2_ollama_adapter_stream_cap_and_normalization() -> None:
    settings = make_test_settings()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.headers.get("host") in {"127.0.0.1:11434", "localhost:11434"}:
            body = json.loads(req.content.decode("utf-8"))
            if body.get("model") == "oversized":
                return httpx.Response(200, content=b"{" + b"a" * 2048)
            if body.get("model") == "empty":
                return httpx.Response(200, json={"message": {"content": "   "}, "done": True})
            return httpx.Response(
                200,
                json={
                    "model": "qwen2.5:7b-instruct",
                    "message": {"role": "assistant", "content": '{"verdict":"approve"}'},
                    "done": True,
                    "done_reason": "stop",
                },
            )
        return httpx.Response(400)

    adapter = OllamaAdapter(
        settings=settings,
        transport=httpx.MockTransport(handler),
        dns_resolver=_loopback_dns,
        max_response_bytes=512,
    )
    resp = await adapter.generate(
        LlmRequest(
            messages=(LlmMessage(role="user", content="Review INFY"),),
            model="qwen2.5:7b-instruct",
            response_json_schema={
                "type": "object",
                "required": ["verdict"],
                "properties": {"verdict": {"type": "string"}},
            },
        )
    )
    assert resp.cloud_egress_used is False
    assert resp.egress_scrubbed is False
    assert resp.finish_reason == "stop"
    assert resp.parsed_json == {"verdict": "approve"}
    assert resp.usage.prompt_tokens is None  # absent -> None, never fabricated 0

    with pytest.raises(LlmResponseValidationError, match="max_response_bytes"):
        await adapter.generate(
            LlmRequest(
                messages=(LlmMessage(role="user", content="hi"),),
                model="oversized",
            )
        )

    with pytest.raises(LlmResponseValidationError, match="empty"):
        await adapter.generate(
            LlmRequest(
                messages=(LlmMessage(role="user", content="hi"),),
                model="empty",
            )
        )


def test_b2_pii_scrubber_patterns_limits_and_fail_closed() -> None:
    payload = {
        "system": "PAN ABCDE1234F, IFSC HDFC0001234",
        "messages": [
            {
                "role": "user",
                "content": (
                    "Aadhaar 2345 6789 0123, BOID IN30012345678901, "
                    "Folio No: 91029384/12, Account No: 1234-5678-9012, "
                    "UPI: riaan.user@okicici, price is 1900.1234"
                ),
            }
        ],
        "api_key": "AIzaSyD1234567890123456789012345",
        "nested": [{"note": "sk-ant-api03-1234567890abcdef123456"}],
    }
    raw_bytes = scrub_outbound_payload(payload)
    text = raw_bytes.decode("utf-8")

    for forbidden in (
        "ABCDE1234F",
        "HDFC0001234",
        "2345 6789 0123",
        "IN30012345678901",
        "91029384/12",
        "1234-5678-9012",
        "riaan.user@okicici",
        "AIzaSyD1234567890123456789012345",
        "sk-ant-api03-1234567890abcdef123456",
    ):
        assert forbidden not in text

    # Legitimate financial decimals must survive intact
    assert "1900.1234" in text

    # Unsupported types & NUL byte fail closed
    with pytest.raises(PiiEgressViolationError):
        scrub_outbound_payload({"bad": b"bytes"})
    with pytest.raises(PiiEgressViolationError):
        scrub_outbound_payload({"bad": object()})
    with pytest.raises(PiiEgressViolationError):
        scrub_outbound_payload({"bad": "abc\x00def"})
    with pytest.raises(PiiEgressViolationError):
        scrub_outbound_payload({"bad": float("nan")})
