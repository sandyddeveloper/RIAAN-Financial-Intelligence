"""PostgreSQL 18 integration tests for Stage B4: Orchestrator, APIs, SSE, RBAC, & Schema."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from app.ai_core.llm.base import LlmRequest, LlmResponse, LlmUsage
from app.ai_core.orchestrator import compute_recommendation_sha256
from app.config.settings import Settings
from app.core.security import create_access_token, hash_password
from app.db.models.accounting import (
    CurrencyExchangeRate,
    Portfolio,
    PortfolioValuation,
    PositionSnapshot,
    PriceHistory,
    TaxLot,
    TaxLotDisposal,
    Transaction,
    TransactionEntry,
)
from app.db.models.ai_core import ResearchRun
from app.db.models.user import AuthSession, User
from app.db.session import dispose_db, init_db
from app.main import create_app
from cryptography.fernet import Fernet
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = [pytest.mark.integration]

_PROTECTED_TABLES = (
    ("transactions", Transaction),
    ("transaction_entries", TransactionEntry),
    ("position_snapshots", PositionSnapshot),
    ("tax_lots", TaxLot),
    ("tax_lot_disposals", TaxLotDisposal),
    ("portfolio_valuations", PortfolioValuation),
    ("price_history", PriceHistory),
    ("currency_exchange_rates", CurrencyExchangeRate),
)


async def _reset_b4_tables(db_engine: AsyncEngine) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE "
                "research_memory, evidence_ledger, research_runs, llm_provider_configs, "
                "portfolio_valuations, tax_lot_disposals, tax_lots, tax_lot_rebuild_runs, "
                "position_snapshots, transaction_entries, transactions, "
                "price_history, currency_exchange_rates, "
                "financial_instruments, accounts, portfolios, "
                "audit_events, auth_sessions, users "
                "RESTART IDENTITY CASCADE"
            )
        )


async def _snapshot_phase_a(session: AsyncSession) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for name, model in _PROTECTED_TABLES:
        rows = (await session.execute(select(model).order_by(model.id.asc()))).scalars().all()
        out[name] = [
            {c.name: getattr(r, c.name) for c in model.__table__.columns} for r in rows
        ]
    return out


async def _seed_user_and_token(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    email: str,
    role: str = "owner",
) -> tuple[User, str]:
    async with session_factory() as db:
        user = User(
            email=email,
            display_name=f"User {role}",
            password_hash=hash_password("StrongPass123!"),
            role=role,
            is_active=True,
        )
        db.add(user)
        await db.flush()
        auth_sess = AuthSession(
            user_id=user.id,
            refresh_token_hash=uuid.uuid4().hex,
            expires_at=datetime.now(UTC) + timedelta(hours=4),
        )
        db.add(auth_sess)
        await db.flush()
        token, _ = create_access_token(
            user_id=user.id,
            session_id=auth_sess.id,
            role=role,
            secret_key=settings.jwt_secret_key.get_secret_value(),
            algorithm=settings.jwt_algorithm,
            expire_minutes=60,
        )
        await db.commit()
        return user, token


async def _seed_portfolio(
    session_factory: async_sessionmaker[AsyncSession], *, user_id: uuid.UUID
) -> Portfolio:
    async with session_factory() as db:
        port = Portfolio(
            user_id=user_id,
            name="Core Equity",
            base_currency="INR",
        )
        db.add(port)
        await db.commit()
        await db.refresh(port)
        return port


class _ScriptedLlmClient:
    def __init__(self, responses: list[dict[str, Any]], *, delay: float = 0.0) -> None:
        self._responses = list(responses)
        self._delay = delay
        self.calls = 0

    @property
    def provider_code(self) -> str:
        return "ollama"

    @property
    def is_local(self) -> bool:
        return True

    async def generate(self, request: LlmRequest) -> LlmResponse:
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        idx = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        payload = self._responses[idx]
        text_out = json.dumps(payload, separators=(",", ":"))
        return LlmResponse(
            provider_code="ollama",
            model=request.model,
            content_text=text_out,
            parsed_json=payload if request.response_json_schema is not None else None,
            usage=LlmUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
            finish_reason="stop",
            cloud_egress_used=False,
            egress_scrubbed=False,
            latency_ms=1.0,
        )


def _make_test_settings(db_engine: AsyncEngine) -> Settings:
    return Settings(
        database_url=str(db_engine.url).replace("+psycopg2", "+asyncpg")
        if "+asyncpg" not in str(db_engine.url)
        else db_engine.url.render_as_string(hide_password=False),
        encryption_master_key=Fernet.generate_key().decode(),
        jwt_secret_key="j" * 32,
        ollama_base_url="http://localhost:11434",
        ollama_default_model="qwen2.5:7b",
    )


@pytest.mark.asyncio
async def test_b4_end_to_end_research_run_rbac_isolation_and_immutability_pg(
    db_engine: AsyncEngine,
) -> None:
    await _reset_b4_tables(db_engine)
    settings = _make_test_settings(db_engine)
    _, session_factory = init_db(settings)
    try:
        owner_a, tok_a = await _seed_user_and_token(
            session_factory, settings=settings, email="owner_a@example.com", role="owner"
        )
        owner_b, tok_b = await _seed_user_and_token(
            session_factory, settings=settings, email="owner_b@example.com", role="owner"
        )
        _viewer, tok_viewer = await _seed_user_and_token(
            session_factory, settings=settings, email="viewer@example.com", role="viewer"
        )
        port_a = await _seed_portfolio(session_factory, user_id=owner_a.id)

        async with session_factory() as s:
            baseline = await _snapshot_phase_a(s)

        app = create_app(settings)
        # Scripted LLM: step 1 calls read-only tool, step 2 synthesizes verified claim
        scripted = _ScriptedLlmClient(
            [
                {
                    "action": "tool_call",
                    "tool_name": "get_portfolio_holdings",
                    "tool_args": {"include_zero": False},
                },
                {
                    "action": "final_synthesis",
                    "summary": "Portfolio currently holds 0 active positions.",
                    "recommendations": [{"title": "Review cash allocation", "type": "advisory"}],
                    "claims": [
                        {
                            "claim_text": "Holdings count is 0",
                            "value": "0",
                            "unit": "COUNT",
                            "evidence_refs": ["E1"],
                            "field_path": "count",
                        }
                    ],
                    "limitations": ["No market orders placed; advisory only."],
                },
            ]
        )
        app.state.llm_client_factory = lambda **_kw: scripted

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            # Viewer RBAC check: cannot configure provider or start runs
            r_view = await client.post(
                "/api/v1/research/providers/ollama",
                json={"default_model": "qwen2.5:7b"},
                headers={"Authorization": f"Bearer {tok_viewer}"},
            )
            assert r_view.status_code == 403

            # Owner A configures Ollama
            r_cfg = await client.post(
                "/api/v1/research/providers/ollama",
                json={"default_model": "qwen2.5:7b", "endpoint_url": "http://127.0.0.1:11434"},
                headers={"Authorization": f"Bearer {tok_a}"},
            )
            assert r_cfg.status_code == 200
            assert r_cfg.json()["data"]["provider_code"] == "ollama"

            # Owner A executes research run
            r_run = await client.post(
                "/api/v1/research/runs",
                json={
                    "query_text": "Summarize my current holdings count.",
                    "portfolio_id": str(port_a.id),
                    "provider_code": "ollama",
                    "allowed_tools": ["get_portfolio_holdings"],
                    "include_memory": False,
                },
                headers={"Authorization": f"Bearer {tok_a}"},
            )
            assert r_run.status_code == 201
            body = r_run.json()["data"]
            run_id = body["id"]
            assert body["status"] == "completed"
            assert body["stall_triggered"] is False
            assert body["evidence_count"] == 1
            assert body["completed_at"] is not None
            assert body["recommendation_sha256"] == compute_recommendation_sha256(
                body["recommendation"]
            )

            # Detail endpoint returns EvidenceLedger entries
            r_det = await client.get(
                f"/api/v1/research/runs/{run_id}",
                headers={"Authorization": f"Bearer {tok_a}"},
            )
            assert r_det.status_code == 200
            assert len(r_det.json()["data"]["evidence_entries"]) == 1
            assert r_det.json()["data"]["evidence_entries"][0]["evidence_code"] == "E1"

            # Cross-tenant isolation: Owner B gets 404 on detail, stream, cancel
            assert (
                await client.get(
                    f"/api/v1/research/runs/{run_id}",
                    headers={"Authorization": f"Bearer {tok_b}"},
                )
            ).status_code == 404
            assert (
                await client.get(
                    f"/api/v1/research/runs/{run_id}/stream",
                    headers={"Authorization": f"Bearer {tok_b}"},
                )
            ).status_code == 404
            assert (
                await client.post(
                    f"/api/v1/research/runs/{run_id}/cancel",
                    headers={"Authorization": f"Bearer {tok_b}"},
                )
            ).status_code == 404

            # Owner A SSE stream on already-completed run returns terminal event
            r_sse = await client.get(
                f"/api/v1/research/runs/{run_id}/stream",
                headers={"Authorization": f"Bearer {tok_a}"},
            )
            assert r_sse.status_code == 200
            assert "event: completed" in r_sse.text

            # Memory CRUD & RBAC
            assert (
                await client.put(
                    "/api/v1/research/memory",
                    json={"memory_key": "risk_profile", "content_text": "Moderate long-term investor."},
                    headers={"Authorization": f"Bearer {tok_viewer}"},
                )
            ).status_code == 403

            r_mem = await client.put(
                "/api/v1/research/memory",
                json={"memory_key": "risk_profile", "content_text": "Moderate long-term investor."},
                headers={"Authorization": f"Bearer {tok_a}"},
            )
            assert r_mem.status_code == 200
            assert (
                await client.delete(
                    "/api/v1/research/memory/risk_profile",
                    headers={"Authorization": f"Bearer {tok_a}"},
                )
            ).status_code == 200

        async with session_factory() as s:
            after = await _snapshot_phase_a(s)
        assert after == baseline
    finally:
        await dispose_db()


@pytest.mark.asyncio
async def test_b4_migration_free_schema_terminal_states_stall_timeout_and_cancel_pg(
    db_engine: AsyncEngine,
) -> None:
    """Verify migration-free Stage B1 ResearchRun schema across degraded, failed, and cancelled."""
    await _reset_b4_tables(db_engine)
    settings = _make_test_settings(db_engine)
    _, session_factory = init_db(settings)
    try:
        owner, tok = await _seed_user_and_token(
            session_factory, settings=settings, email="owner_states@example.com", role="owner"
        )
        port = await _seed_portfolio(session_factory, user_id=owner.id)
        app = create_app(settings)
        transport = httpx.ASGITransport(app=app)

        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            # 1) Stall -> degraded
            app.state.llm_client_factory = lambda **_kw: _ScriptedLlmClient(
                [
                    {"action": "tool_call", "tool_name": "get_portfolio_holdings", "tool_args": {}},
                    {"action": "tool_call", "tool_name": "get_portfolio_holdings", "tool_args": {}},
                    {
                        "action": "final_synthesis",
                        "summary": "Stall fallback synthesis.",
                        "recommendations": [],
                        "claims": [],
                        "limitations": ["Stopped after duplicate tool call."],
                    },
                ]
            )
            r_stall = await client.post(
                "/api/v1/research/runs",
                json={
                    "query_text": "Check stall behavior",
                    "portfolio_id": str(port.id),
                    "allowed_tools": ["get_portfolio_holdings"],
                    "include_memory": False,
                },
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r_stall.status_code == 201
            assert r_stall.json()["data"]["status"] == "degraded"
            assert r_stall.json()["data"]["stall_triggered"] is True
            assert r_stall.json()["data"]["completed_at"] is not None

            # 2) Timeout -> failed
            app.state.llm_client_factory = lambda **_kw: _ScriptedLlmClient(
                [{"action": "final_synthesis", "summary": "Too late", "recommendations": [], "claims": [], "limitations": []}],
                delay=0.3,
            )
            r_to = await client.post(
                "/api/v1/research/runs",
                json={
                    "query_text": "Trigger timeout",
                    "timeout_seconds": 0.05,
                    "include_memory": False,
                },
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r_to.status_code == 201
            assert r_to.json()["data"]["status"] == "failed"
            assert r_to.json()["data"]["error_code"] == "RESEARCH_RUN_TIMEOUT"
            assert r_to.json()["data"]["completed_at"] is not None

            # 3) Async run + cancel -> cancelled
            app.state.llm_client_factory = lambda **_kw: _ScriptedLlmClient(
                [{"action": "final_synthesis", "summary": "Slow", "recommendations": [], "claims": [], "limitations": []}],
                delay=2.0,
            )
            r_async = await client.post(
                "/api/v1/research/runs",
                json={
                    "query_text": "Run asynchronously then cancel",
                    "async_execution": True,
                    "include_memory": False,
                },
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r_async.status_code == 202
            async_id = r_async.json()["data"]["id"]
            assert r_async.json()["data"]["status"] == "running"

            r_cancel = await client.post(
                f"/api/v1/research/runs/{async_id}/cancel",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r_cancel.status_code == 200
            assert r_cancel.json()["data"]["status"] == "cancelled"
            assert r_cancel.json()["data"]["cancelled"] is True
            assert r_cancel.json()["data"]["completed_at"] is not None

        # Verify all rows directly in PostgreSQL ResearchRun table
        async with session_factory() as db:
            rows = (
                await db.execute(
                    select(ResearchRun).where(ResearchRun.user_id == owner.id)
                )
            ).scalars().all()
            statuses = {r.status for r in rows}
            assert statuses == {"degraded", "failed", "cancelled"}
            assert all(r.completed_at is not None for r in rows)
            assert all(isinstance(r, ResearchRun) for r in rows)

            # 4) Stale-run recovery recovers old 'running' rows to 'failed'
            stale_run = ResearchRun(
                user_id=owner.id,
                llm_provider="ollama",
                llm_model="qwen2.5:7b",
                cloud_egress_used=False,
                query_text="Stale crashed run",
                query_sha256="a" * 64,
                status="running",
                stall_triggered=False,
                created_at=datetime.now(UTC) - timedelta(hours=2),
            )
            db.add(stale_run)
            await db.commit()
            stale_id = stale_run.id

        from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher
        from app.ai_core.orchestrator import ResearchOrchestrator

        orch = ResearchOrchestrator(
            session_factory=session_factory,
            settings=settings,
            keyring=KeyringSecretCipher(
                {1: settings.encryption_master_key.get_secret_value()}, primary_version=1
            ),
        )
        recovered_count = await orch.recover_stale_running_runs(max_age_seconds=300.0)
        assert recovered_count == 1
        async with session_factory() as db:
            recovered_row = (
                await db.execute(select(ResearchRun).where(ResearchRun.id == stale_id))
            ).scalar_one()
            assert recovered_row.status == "failed"
            assert recovered_row.error_code == "STALE_RUN_RECOVERED"
            assert recovered_row.recommendation_sha256 is None
            assert recovered_row.completed_at is not None

        # 5) Lifespan-scheduled startup stale-run recovery + 5-min age threshold
        async with session_factory() as db:
            old_stale = ResearchRun(
                user_id=owner.id,
                llm_provider="ollama",
                llm_model="qwen2.5:7b",
                cloud_egress_used=False,
                query_text="Lifespan stale run",
                query_sha256="b" * 64,
                status="running",
                stall_triggered=False,
                created_at=datetime.now(UTC) - timedelta(minutes=6),
            )
            fresh_running = ResearchRun(
                user_id=owner.id,
                llm_provider="ollama",
                llm_model="qwen2.5:7b",
                cloud_egress_used=False,
                query_text="Fresh active run",
                query_sha256="c" * 64,
                status="running",
                stall_triggered=False,
                created_at=datetime.now(UTC) - timedelta(seconds=30),
            )
            db.add_all([old_stale, fresh_running])
            await db.commit()
            old_id, fresh_id = old_stale.id, fresh_running.id

        lifespan_app = create_app(settings)
        async with lifespan_app.router.lifespan_context(lifespan_app):
            pass

        _, session_factory = init_db(settings)
        async with session_factory() as db:
            old_row = (
                await db.execute(select(ResearchRun).where(ResearchRun.id == old_id))
            ).scalar_one()
            fresh_row = (
                await db.execute(select(ResearchRun).where(ResearchRun.id == fresh_id))
            ).scalar_one()
            assert old_row.status == "failed"
            assert old_row.error_code == "STALE_RUN_RECOVERED"
            assert old_row.recommendation_sha256 is None
            assert old_row.completed_at is not None
            assert fresh_row.status == "running"
            assert fresh_row.completed_at is None
    finally:
        await dispose_db()


@pytest.mark.asyncio
async def test_b4_cross_tenant_cancel_does_not_cancel_other_owners_active_task_pg(
    db_engine: AsyncEngine,
) -> None:
    """Owner B attempting to cancel Owner A's active run gets 404 and does NOT cancel A's task."""
    await _reset_b4_tables(db_engine)
    settings = _make_test_settings(db_engine)
    _, session_factory = init_db(settings)
    try:
        _owner_a, tok_a = await _seed_user_and_token(
            session_factory, settings=settings, email="active_a@example.com", role="owner"
        )
        _owner_b, tok_b = await _seed_user_and_token(
            session_factory, settings=settings, email="active_b@example.com", role="owner"
        )
        app = create_app(settings)
        app.state.llm_client_factory = lambda **_kw: _ScriptedLlmClient(
            [
                {
                    "action": "final_synthesis",
                    "summary": "Completed safely despite cross-tenant cancel attempt.",
                    "recommendations": [],
                    "claims": [],
                    "limitations": [],
                }
            ],
            delay=0.2,
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            r_start = await client.post(
                "/api/v1/research/runs",
                json={
                    "query_text": "Active run for Owner A",
                    "async_execution": True,
                    "include_memory": False,
                },
                headers={"Authorization": f"Bearer {tok_a}"},
            )
            assert r_start.status_code == 202
            run_id = uuid.UUID(r_start.json()["data"]["id"])

            # Owner B attempts to cancel Owner A's active run
            r_cross = await client.post(
                f"/api/v1/research/runs/{run_id}/cancel",
                headers={"Authorization": f"Bearer {tok_b}"},
            )
            assert r_cross.status_code == 404

            # Owner A's background task must NOT be cancelled
            task = app.state.research_event_bus.get_task(run_id)
            if task is not None:
                await task
                assert not task.cancelled()

            r_det = await client.get(
                f"/api/v1/research/runs/{run_id}",
                headers={"Authorization": f"Bearer {tok_a}"},
            )
            assert r_det.status_code == 200
            assert r_det.json()["data"]["status"] == "completed"
    finally:
        await dispose_db()
