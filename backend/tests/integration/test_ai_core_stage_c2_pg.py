"""PostgreSQL 18 integration & security tests for Stage C2: DAG API, Broadcast SSE, & Recovery."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher
from app.ai_core.dag.executor import DagResearchOrchestrator
from app.ai_core.llm.base import LlmRequest, LlmResponse, LlmUsage
from app.ai_core.orchestrator import ResearchEventBus, ResearchOrchestrator, RunStreamChannel
from app.config.settings import Settings
from app.core.security import create_access_token, hash_password
from app.db.models.accounting import Portfolio
from app.db.models.ai_core import ResearchRun, SpecialistNodeRun
from app.db.models.user import AuthSession, User
from app.db.session import dispose_db, init_db
from app.main import create_app
from cryptography.fernet import Fernet
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = [pytest.mark.integration]


async def _reset_c2_tables(db_engine: AsyncEngine) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE "
                "reviewer_verdicts, specialist_node_runs, "
                "research_memory, evidence_ledger, research_runs, llm_provider_configs, "
                "portfolios, audit_events, auth_sessions, users "
                "RESTART IDENTITY CASCADE"
            )
        )


def _make_settings(db_engine: AsyncEngine) -> Settings:
    return Settings(
        database_url=db_engine.url.render_as_string(hide_password=False),
        encryption_master_key=Fernet.generate_key().decode(),
        jwt_secret_key="j" * 32,
        ollama_base_url="http://localhost:11434",
        ollama_default_model="qwen2.5:7b",
        allowed_hosts="127.0.0.1,localhost,testserver",
    )


async def _seed_user_token_and_portfolio(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    email: str,
    role: str = "owner",
) -> tuple[User, str, Portfolio]:
    async with session_factory() as db:
        user = User(
            email=email,
            display_name=f"C2 {role}",
            password_hash=hash_password("StrongPass123!"),
            role=role,
            is_active=True,
        )
        db.add(user)
        await db.flush()
        auth_sess = AuthSession(
            user_id=user.id,
            refresh_token_hash=uuid.uuid4().hex,
            expires_at=datetime.now(UTC) + timedelta(hours=2),
        )
        db.add(auth_sess)
        await db.flush()
        port = Portfolio(user_id=user.id, name=f"Port {email[:6]}", base_currency="INR")
        db.add(port)
        await db.commit()
        token, _ = create_access_token(
            user_id=user.id,
            session_id=auth_sess.id,
            role=user.role,
            secret_key=settings.jwt_secret_key.get_secret_value(),
            algorithm=settings.jwt_algorithm,
            expire_minutes=60,
        )
        return user, token, port


class _DagApiMockLlm:
    def __init__(
        self,
        *,
        delay_by_agent: dict[str, float] | None = None,
        single_delay: float = 0.0,
        fail_agent: str | None = None,
    ) -> None:
        self._delay_by_agent = delay_by_agent or {}
        self._single_delay = single_delay
        self._fail_agent = fail_agent

    @property
    def provider_code(self) -> str:
        return "ollama"

    @property
    def is_local(self) -> bool:
        return True

    async def generate(self, request: LlmRequest) -> LlmResponse:
        sys_msg = request.messages[0].content
        if "Independent Reviewer" in sys_msg:
            if "independent_reviewer" in self._delay_by_agent:
                await asyncio.sleep(self._delay_by_agent["independent_reviewer"])
            if self._fail_agent == "independent_reviewer":
                raise RuntimeError("Injected failure in independent_reviewer")
            payload: dict[str, Any] = {
                "verdict": "approved",
                "mandatory_caveats": [],
                "policy_violations": [],
                "critique_summary": "Verified cleanly.",
            }
        elif "single" in sys_msg.lower() or "RIAAN" in sys_msg and "," not in sys_msg[:60]:
            if self._single_delay > 0:
                await asyncio.sleep(self._single_delay)
            payload = {
                "summary": "Single agent complete.",
                "recommendations": [],
                "claims": [],
                "limitations": [],
            }
        else:
            agent_code = "unknown"
            for word in sys_msg.split():
                if word.endswith(","):
                    agent_code = word[:-1]
                    break
            if agent_code in self._delay_by_agent:
                await asyncio.sleep(self._delay_by_agent[agent_code])
            if self._fail_agent and agent_code == self._fail_agent:
                raise RuntimeError(f"Injected failure in {agent_code}")
            payload = {
                "summary": f"{agent_code} ok.",
                "findings": [],
                "claims": [],
                "limitations": [],
                "evidence_refs": [],
            }
        return LlmResponse(
            provider_code="ollama",
            model=request.model,
            content_text=json.dumps(payload, separators=(",", ":")),
            parsed_json=payload,
            usage=LlmUsage(prompt_tokens=5, completion_tokens=5, total_tokens=10),
            finish_reason="stop",
            cloud_egress_used=False,
            egress_scrubbed=False,
            latency_ms=1.0,
        )


def _parse_sse_events(body: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in body.strip().split("\n\n"):
        if not block.strip():
            continue
        ev_name = "message"
        data_raw = "{}"
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_raw = line[5:].strip()
        events.append({"event": ev_name, "data": json.loads(data_raw)})
    return events


@pytest.mark.asyncio
async def test_c2_dag_routing_validation_inspection_truncation_and_no_channel_reconnect_pg(
    db_engine: AsyncEngine,
) -> None:
    """Covers C2-04..C2-09, C2-16, C2-17, C2-22."""
    await _reset_c2_tables(db_engine)
    settings = _make_settings(db_engine)
    init_db(settings)
    try:
        factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
        user_a, tok_a, port_a = await _seed_user_token_and_portfolio(
            factory, settings=settings, email=f"c2a_{uuid.uuid4().hex[:6]}@example.com"
        )
        _user_b, tok_b, _port_b = await _seed_user_token_and_portfolio(
            factory, settings=settings, email=f"c2b_{uuid.uuid4().hex[:6]}@example.com"
        )
        app = create_app(settings)
        app.state.provider_keyring = KeyringSecretCipher(
            {1: settings.encryption_master_key.get_secret_value()}, primary_version=1
        )
        app.state.llm_client_factory = lambda **_kw: _DagApiMockLlm()
        headers_a = {"Authorization": f"Bearer {tok_a}"}
        headers_b = {"Authorization": f"Bearer {tok_b}"}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # C2-05: explicit allowed_tools or skill_names rejected in DAG mode (even [])
            r_bad_tools = await client.post(
                "/api/v1/research/runs",
                headers=headers_a,
                json={
                    "query_text": "DAG bad tools",
                    "portfolio_id": str(port_a.id),
                    "execution_mode": "dag",
                    "allowed_tools": [],
                },
            )
            assert r_bad_tools.status_code == 422

            r_bad_skills = await client.post(
                "/api/v1/research/runs",
                headers=headers_a,
                json={
                    "query_text": "DAG bad skills",
                    "portfolio_id": str(port_a.id),
                    "execution_mode": "dag",
                    "skill_names": [],
                },
            )
            assert r_bad_skills.status_code == 422

            # C2-06: node timeout > global timeout rejected
            r_bad_to = await client.post(
                "/api/v1/research/runs",
                headers=headers_a,
                json={
                    "query_text": "DAG bad timeout",
                    "portfolio_id": str(port_a.id),
                    "execution_mode": "dag",
                    "dag_node_timeout_seconds": 60.0,
                    "dag_global_timeout_seconds": 30.0,
                },
            )
            assert r_bad_to.status_code == 422

            # Sync DAG execution returns 201 with execution_mode='dag' and verdict
            r_sync = await client.post(
                "/api/v1/research/runs",
                headers=headers_a,
                json={
                    "query_text": "Full sync DAG run",
                    "portfolio_id": str(port_a.id),
                    "execution_mode": "dag",
                    "dag_node_timeout_seconds": 15.0,
                    "dag_global_timeout_seconds": 60.0,
                },
            )
            assert r_sync.status_code == 201, r_sync.text
            run_data = r_sync.json()["data"]
            run_id = run_data["id"]
            assert run_data["execution_mode"] == "dag"
            assert run_data["status"] in {"completed", "degraded"}, run_data
            assert run_data["verdict"]["verdict"] == "approved"

            # C2-12: registry entry cleaned up after completion
            assert app.state.research_event_bus.get_run_control(uuid.UUID(run_id)) is None

            # Detail & node inspection endpoints
            r_detail = await client.get(f"/api/v1/research/runs/{run_id}", headers=headers_a)
            assert r_detail.status_code == 200
            detail = r_detail.json()["data"]
            assert len(detail["node_runs"]) == 13
            assert detail["reviewer_verdict"]["verdict"] == "approved"

            r_nodes = await client.get(f"/api/v1/research/runs/{run_id}/nodes", headers=headers_a)
            assert r_nodes.status_code == 200
            assert len(r_nodes.json()["data"]) == 13

            r_node = await client.get(
                f"/api/v1/research/runs/{run_id}/nodes/independent_reviewer",
                headers=headers_a,
            )
            assert r_node.status_code == 200
            assert r_node.json()["data"]["agent_code"] == "independent_reviewer"
            assert r_node.json()["data"]["output_truncated"] is False

            # C2-16: oversized output_json (>32 KiB) sets output_truncated=True & omits output_json
            async with factory() as db:
                await db.execute(
                    update(SpecialistNodeRun)
                    .where(
                        SpecialistNodeRun.research_run_id == uuid.UUID(run_id),
                        SpecialistNodeRun.agent_code == "portfolio_holdings_analyst",
                    )
                    .values(output_json={"blob": "x" * 40_000})
                )
                await db.commit()
            r_trunc = await client.get(
                f"/api/v1/research/runs/{run_id}/nodes/portfolio_holdings_analyst",
                headers=headers_a,
            )
            assert r_trunc.status_code == 200
            assert r_trunc.json()["data"]["output_truncated"] is True
            assert r_trunc.json()["data"]["output_json"] is None

            # Cross-tenant isolation -> 404 across all inspection endpoints
            for path in (
                f"/api/v1/research/runs/{run_id}",
                f"/api/v1/research/runs/{run_id}/nodes",
                f"/api/v1/research/runs/{run_id}/nodes/independent_reviewer",
                f"/api/v1/research/runs/{run_id}/stream",
            ):
                assert (await client.get(path, headers=headers_b)).status_code == 404
            assert (
                await client.post(f"/api/v1/research/runs/{run_id}/cancel", headers=headers_b)
            ).status_code == 404

            # C2-17 / C2-22: Terminal reconnect on a fresh ResearchEventBus (no channel)
            app.state.research_event_bus = ResearchEventBus()
            r_stream = await client.get(
                f"/api/v1/research/runs/{run_id}/stream", headers=headers_a
            )
            assert r_stream.status_code == 200
            events = _parse_sse_events(r_stream.text)
            assert len(events) == 1
            term_ev = events[0]
            assert term_ev["event"] in {"completed", "degraded"}
            assert term_ev["data"]["seq"] == 1
            assert term_ev["data"]["is_snapshot_terminal"] is True
            assert len(term_ev["data"]["stream_instance_id"]) == 36
            assert term_ev["data"]["verdict"]["verdict"] == "approved"
    finally:
        await dispose_db()


@pytest.mark.asyncio
async def test_c2_sync_failed_dag_returns_201_and_authoritative_cancel_idempotency_pg(
    db_engine: AsyncEngine,
) -> None:
    """Covers C2-03, C2-07, C2-11, C2-14, C2-18."""
    await _reset_c2_tables(db_engine)
    settings = _make_settings(db_engine)
    init_db(settings)
    try:
        factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
        _user_a, tok_a, port_a = await _seed_user_token_and_portfolio(
            factory, settings=settings, email=f"c2c_{uuid.uuid4().hex[:6]}@example.com"
        )
        _user_b, tok_b, _port_b = await _seed_user_token_and_portfolio(
            factory, settings=settings, email=f"c2d_{uuid.uuid4().hex[:6]}@example.com"
        )
        app = create_app(settings)
        app.state.provider_keyring = KeyringSecretCipher(
            {1: settings.encryption_master_key.get_secret_value()}, primary_version=1
        )
        app.state.llm_client_factory = lambda **_kw: _DagApiMockLlm(
            fail_agent="independent_reviewer"
        )
        headers_a = {"Authorization": f"Bearer {tok_a}"}
        headers_b = {"Authorization": f"Bearer {tok_b}"}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # C2-07: sync DAG failure returns 201 with persisted status='failed'
            r_fail = await client.post(
                "/api/v1/research/runs",
                headers=headers_a,
                json={
                    "query_text": "Reviewer failure sync DAG",
                    "portfolio_id": str(port_a.id),
                    "execution_mode": "dag",
                },
            )
            assert r_fail.status_code == 201
            assert r_fail.json()["data"]["status"] == "failed"

            # Async DAG cancellation + duplicate idempotency + cross-tenant 404
            app.state.llm_client_factory = lambda **_kw: _DagApiMockLlm(
                delay_by_agent={"indian_equity_specialist": 2.0}
            )
            r_async = await client.post(
                "/api/v1/research/runs",
                headers=headers_a,
                json={
                    "query_text": "Cancelable async DAG",
                    "portfolio_id": str(port_a.id),
                    "execution_mode": "dag",
                    "async_execution": True,
                },
            )
            assert r_async.status_code == 202
            run_id = r_async.json()["data"]["id"]
            bus: ResearchEventBus = app.state.research_event_bus
            assert bus.get_run_control(uuid.UUID(run_id)) is not None

            # User B cannot cancel User A's active run
            assert (
                await client.post(f"/api/v1/research/runs/{run_id}/cancel", headers=headers_b)
            ).status_code == 404
            assert bus.get_run_control(uuid.UUID(run_id)) is not None

            # Wait briefly so task is actively running inside DAG
            await asyncio.sleep(0.08)

            r_cancel1 = await client.post(
                f"/api/v1/research/runs/{run_id}/cancel", headers=headers_a
            )
            assert r_cancel1.status_code == 200
            assert r_cancel1.json()["data"]["status"] == "cancelled"
            assert r_cancel1.json()["data"]["cancelled"] is True

            # Duplicate cancel returns cancelled=False and no second terminal event
            r_cancel2 = await client.post(
                f"/api/v1/research/runs/{run_id}/cancel", headers=headers_a
            )
            assert r_cancel2.status_code == 200
            assert r_cancel2.json()["data"]["status"] == "cancelled"
            assert r_cancel2.json()["data"]["cancelled"] is False

            # Allow background task cleanup to settle
            for _ in range(30):
                if bus.get_run_control(uuid.UUID(run_id)) is None:
                    break
                await asyncio.sleep(0.05)
            assert bus.get_run_control(uuid.UUID(run_id)) is None
    finally:
        await dispose_db()


@pytest.mark.asyncio
async def test_c2_broadcast_overflow_gap_heartbeat_reconcile_and_disconnect_pg(
    db_engine: AsyncEngine,
) -> None:
    """Covers C2-10, C2-15, C2-19, C2-20, C2-21, C2-23, C2-24."""
    await _reset_c2_tables(db_engine)
    settings = _make_settings(db_engine)
    init_db(settings)
    try:
        # 1) Unit-style broadcast overflow isolation, seq gap detection, & heartbeat exclusion
        ch = RunStreamChannel(max_non_terminal=16, stamp_envelope=True)
        sub_small, q_small, wm_small = ch.subscribe(max_non_terminal=2)
        sub_full, q_full, wm_full = ch.subscribe(max_non_terminal=16)
        assert wm_small == 0 and wm_full == 0

        for i in range(5):
            ch.emit_non_terminal(
                {"event": "dag_node_completed", "data": {"agent_code": f"n{i}", "status": "completed"}}
            )
        ch.emit_terminal({"event": "completed", "data": {"status": "completed"}})

        async def _never_disc() -> bool:
            return False

        ev_small = [
            e
            async for e in ch.iter_events(
                is_disconnected=_never_disc,
                poll_interval=0.02,
                subscriber_id=sub_small,
                queue=q_small,
            )
        ]
        ev_full = [
            e
            async for e in ch.iter_events(
                is_disconnected=_never_disc,
                poll_interval=0.02,
                subscriber_id=sub_full,
                queue=q_full,
            )
        ]
        # Subscriber B (full queue) received all 5 domain events + terminal with contiguous seq 1..6
        assert [e["data"]["seq"] for e in ev_full] == [1, 2, 3, 4, 5, 6]
        # Subscriber A (maxsize=2) evicted oldest 3, saw detectable gap (first seq=4 > 0+1), still got terminal seq=6
        assert [e["data"]["seq"] for e in ev_small] == [4, 5, 6]
        assert ev_small[0]["data"]["seq"] > wm_small + 1
        assert ev_small[-1]["event"] == "completed"
        assert ev_small[-1]["data"]["stream_instance_id"] == ch.stream_instance_id

        # 2) Heartbeat has NO seq & transient DB error in reconcile_fn keeps stream alive (C2-19 / C2-23)
        ch2 = RunStreamChannel(stamp_envelope=True)
        sub2, q2, _wm2 = ch2.subscribe()
        attempts = 0

        async def _flaky_reconcile() -> dict[str, Any] | None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient DB blip")
            return ch2.get_or_set_terminal(
                {
                    "event": "completed",
                    "data": {
                        "stream_instance_id": ch2.stream_instance_id,
                        "is_snapshot_terminal": True,
                        "status": "completed",
                    },
                }
            )

        ev2 = [
            e
            async for e in ch2.iter_events(
                is_disconnected=_never_disc,
                poll_interval=0.02,
                heartbeat_interval=0.03,
                reconcile_fn=_flaky_reconcile,
                reconcile_interval=0.03,
                subscriber_id=sub2,
                queue=q2,
            )
        ]
        heartbeats = [e for e in ev2 if e["event"] == "heartbeat"]
        assert heartbeats
        assert all("seq" not in h["data"] for h in heartbeats)
        assert ev2[-1]["event"] == "completed"
        assert ev2[-1]["data"]["seq"] == 1
        assert attempts >= 2

        # 2a) C2-25: Concurrent reconciliation, normal event emission, and terminal publication
        # must allocate strictly unique monotonic seq and converge on ONE terminal event.
        ch_race = RunStreamChannel(stamp_envelope=True)
        sub_r1, q_r1, _ = ch_race.subscribe()
        sub_r2, q_r2, _ = ch_race.subscribe()
        ch_race.emit_non_terminal(
            {"event": "dag_node_started", "data": {"agent_code": "n1", "status": "running"}}
        )
        t_rec_1 = ch_race.get_or_set_terminal(
            {"event": "completed", "data": {"status": "completed", "is_snapshot_terminal": True}}
        )
        # Subsequent normal event and competing emit_terminal / reconciliation are rejected or reused
        seq_after_emit = ch_race.emit_non_terminal(
            {"event": "dag_node_completed", "data": {"agent_code": "n1", "status": "completed"}}
        )
        assert seq_after_emit == t_rec_1["data"]["seq"]
        assert (
            ch_race.emit_terminal(
                {"event": "failed", "data": {"status": "failed", "is_snapshot_terminal": False}}
            )
            is False
        )
        t_rec_2 = ch_race.get_or_set_terminal(
            {"event": "cancelled", "data": {"status": "cancelled", "is_snapshot_terminal": True}}
        )
        assert t_rec_1 == t_rec_2
        assert t_rec_1["data"]["seq"] == 2
        ev_r1 = [
            e
            async for e in ch_race.iter_events(
                is_disconnected=_never_disc,
                poll_interval=0.02,
                subscriber_id=sub_r1,
                queue=q_r1,
            )
        ]
        ev_r2 = [
            e
            async for e in ch_race.iter_events(
                is_disconnected=_never_disc,
                poll_interval=0.02,
                subscriber_id=sub_r2,
                queue=q_r2,
            )
        ]
        assert [e["data"]["seq"] for e in ev_r1] == [1, 2]
        assert [e["data"]["seq"] for e in ev_r2] == [1, 2]
        assert ev_r1[-1] == ev_r2[-1] == t_rec_1

        # 2b) C2-21: Mid-flight join watermark matches channel.current_seq & next event is wm+1
        ch3 = RunStreamChannel(stamp_envelope=True)
        ch3.emit_non_terminal({"event": "dag_node_started", "data": {"agent_code": "a", "status": "running"}})
        ch3.emit_non_terminal({"event": "dag_node_completed", "data": {"agent_code": "a", "status": "completed"}})
        sub3, q3, wm3 = ch3.subscribe()
        assert wm3 == 2
        ch3.emit_non_terminal({"event": "dag_node_started", "data": {"agent_code": "b", "status": "running"}})
        next_ev = q3.get_nowait()
        assert next_ev["data"]["seq"] == wm3 + 1
        ch3.unsubscribe(sub3)

        # 3) C2-20: SSE disconnect does NOT cancel underlying running ResearchRun
        factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
        _user_a, tok_a, port_a = await _seed_user_token_and_portfolio(
            factory, settings=settings, email=f"c2disc_{uuid.uuid4().hex[:6]}@example.com"
        )
        app = create_app(settings)
        app.state.provider_keyring = KeyringSecretCipher(
            {1: settings.encryption_master_key.get_secret_value()}, primary_version=1
        )
        app.state.llm_client_factory = lambda **_kw: _DagApiMockLlm(
            delay_by_agent={"indian_equity_specialist": 0.4}
        )
        headers_a = {"Authorization": f"Bearer {tok_a}"}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            r_async = await client.post(
                "/api/v1/research/runs",
                headers=headers_a,
                json={
                    "query_text": "Disconnect resilience DAG",
                    "portfolio_id": str(port_a.id),
                    "execution_mode": "dag",
                    "async_execution": True,
                },
            )
            assert r_async.status_code == 202
            run_id = r_async.json()["data"]["id"]

            # Open stream, read initial dag_snapshot, then abruptly close stream
            async with client.stream(
                "GET", f"/api/v1/research/runs/{run_id}/stream", headers=headers_a
            ) as stream_resp:
                assert stream_resp.status_code == 200
                chunk = await stream_resp.aiter_lines().__anext__()
                assert "dag_snapshot" in chunk

            # Wait for background run to finish -> MUST complete, NOT be cancelled!
            for _ in range(40):
                r_chk = await client.get(f"/api/v1/research/runs/{run_id}", headers=headers_a)
                st = r_chk.json()["data"]["status"]
                if st != "running":
                    break
                await asyncio.sleep(0.05)
            assert st in {"completed", "degraded"}
    finally:
        await dispose_db()


@pytest.mark.asyncio
async def test_c2_partitioned_stale_run_recovery_pg(db_engine: AsyncEngine) -> None:
    """C2-01: Single recovery skips DAG runs; DAG recovery finalizes parent & all child nodes."""
    await _reset_c2_tables(db_engine)
    settings = _make_settings(db_engine)
    keyring = KeyringSecretCipher(
        {1: settings.encryption_master_key.get_secret_value()}, primary_version=1
    )
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    user, _tok, port = await _seed_user_token_and_portfolio(
        factory, settings=settings, email=f"c2rec_{uuid.uuid4().hex[:6]}@example.com"
    )
    single_orch = ResearchOrchestrator(
        session_factory=factory, settings=settings, keyring=keyring
    )
    dag_orch = DagResearchOrchestrator(
        session_factory=factory, settings=settings, keyring=keyring
    )
    prep_single = await single_orch.prepare_run(
        user_id=user.id, query_text="stale single", portfolio_id=port.id
    )
    prep_dag = await dag_orch.prepare_dag_run(
        user_id=user.id, query_text="stale dag", portfolio_id=port.id
    )

    old_ts = datetime.now(UTC) - timedelta(seconds=600)
    async with factory() as db:
        await db.execute(
            update(ResearchRun)
            .where(ResearchRun.id.in_([prep_single.run.id, prep_dag.run.id]))
            .values(created_at=old_ts)
        )
        # Mark one node running and one node completed
        await db.execute(
            update(SpecialistNodeRun)
            .where(
                SpecialistNodeRun.research_run_id == prep_dag.run.id,
                SpecialistNodeRun.agent_code == "portfolio_holdings_analyst",
            )
            .values(status="running")
        )
        await db.execute(
            update(SpecialistNodeRun)
            .where(
                SpecialistNodeRun.research_run_id == prep_dag.run.id,
                SpecialistNodeRun.agent_code == "fx_macro_analyst",
            )
            .values(
                status="completed",
                output_json={"summary": "done"},
                output_sha256="a" * 64,
            )
        )
        await db.commit()

    # Step 1: Single-agent recovery MUST touch only the single run
    rec_single = await single_orch.recover_stale_running_runs(max_age_seconds=300.0)
    assert rec_single == 1

    async with factory() as db:
        dag_after_single = (
            await db.execute(select(ResearchRun).where(ResearchRun.id == prep_dag.run.id))
        ).scalar_one()
        assert dag_after_single.status == "running"

    # Step 2: DAG recovery finalizes DAG parent + orphaned running/pending nodes, keeps completed
    rec_dag = await dag_orch.recover_stale_running_dag_runs(max_age_seconds=300.0)
    assert rec_dag == 1

    async with factory() as db:
        dag_final = (
            await db.execute(select(ResearchRun).where(ResearchRun.id == prep_dag.run.id))
        ).scalar_one()
        assert dag_final.status == "failed"
        assert dag_final.error_code == "STALE_RUN_RECOVERED"

        nodes = (
            await db.execute(
                select(SpecialistNodeRun).where(
                    SpecialistNodeRun.research_run_id == prep_dag.run.id
                )
            )
        ).scalars().all()
        assert len(nodes) == 13
        by_code = {n.agent_code: n for n in nodes}
        assert by_code["fx_macro_analyst"].status == "completed"
        assert by_code["portfolio_holdings_analyst"].status == "failed"
        assert by_code["portfolio_holdings_analyst"].error_code == "STALE_RUN_RECOVERED"
        assert all(
            n.status in {"completed", "degraded", "failed", "skipped", "cancelled"}
            for n in nodes
        )
