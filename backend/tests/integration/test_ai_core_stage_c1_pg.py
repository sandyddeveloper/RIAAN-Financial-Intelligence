"""PostgreSQL 18 integration tests for Stage C1: 13-node DAG, fencing, evidence, & recovery."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher
from app.ai_core.dag.executor import (
    DagResearchOrchestrator,
)
from app.ai_core.errors import EvidenceValidationError
from app.ai_core.evidence import EvidenceLedgerService
from app.ai_core.llm.base import LlmRequest, LlmResponse, LlmUsage
from app.config.settings import Settings
from app.core.security import hash_password
from app.db.models.accounting import Portfolio
from app.db.models.ai_core import (
    EvidenceLedgerEntry,
    ResearchRun,
    ReviewerVerdict,
    SpecialistNodeRun,
)
from app.db.models.user import User
from cryptography.fernet import Fernet
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = [pytest.mark.integration]


async def _reset_c1_tables(db_engine: AsyncEngine) -> None:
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
    )


async def _seed_owner_and_portfolio(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[User, Portfolio]:
    async with session_factory() as db:
        user = User(
            email=f"c1_{uuid.uuid4().hex[:8]}@example.com",
            display_name="Stage C1 Owner",
            password_hash=hash_password("StrongPass123!"),
            role="owner",
            is_active=True,
        )
        db.add(user)
        await db.flush()
        port = Portfolio(user_id=user.id, name="C1 Portfolio", base_currency="INR")
        db.add(port)
        await db.commit()
        await db.refresh(user)
        await db.refresh(port)
        return user, port


class _DagMockLlmClient:
    def __init__(
        self,
        *,
        delay_by_agent: dict[str, float] | None = None,
        fail_agent: str | None = None,
        cancel_agent: str | None = None,
        inject_ungrounded_prose_in_synth: bool = False,
        reviewer_verdict: str = "approved",
    ) -> None:
        self._delay_by_agent = delay_by_agent or {}
        self._fail_agent = fail_agent
        self._cancel_agent = cancel_agent
        self._inject_ungrounded = inject_ungrounded_prose_in_synth
        self._reviewer_verdict = reviewer_verdict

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
            payload: dict[str, Any] = {
                "verdict": self._reviewer_verdict,
                "mandatory_caveats": [],
                "policy_violations": [],
                "critique_summary": "All claims checked against evidence.",
            }
        else:
            agent_code = "unknown"
            for word in sys_msg.split():
                if word.endswith(","):
                    agent_code = word[:-1]
                    break
            if agent_code in self._delay_by_agent:
                await asyncio.sleep(self._delay_by_agent[agent_code])
            if self._cancel_agent and agent_code == self._cancel_agent:
                raise asyncio.CancelledError()
            if self._fail_agent and agent_code == self._fail_agent:
                raise RuntimeError(f"Injected failure in {agent_code}")
            summary = f"{agent_code} completed cleanly."
            if self._inject_ungrounded and agent_code == "synthesis_strategist":
                summary = "Portfolio achieved 42.5% unverified return."
            payload = {
                "summary": summary,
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


@pytest.mark.asyncio
async def test_c1_full_13_node_dag_and_reviewer_downgrade_pg(db_engine: AsyncEngine) -> None:
    await _reset_c1_tables(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    settings = _make_settings(db_engine)
    keyring = KeyringSecretCipher({1: settings.encryption_master_key.get_secret_value()}, primary_version=1)
    user, port = await _seed_owner_and_portfolio(factory)

    # 1) Clean 13-node DAG run
    orch = DagResearchOrchestrator(
        session_factory=factory,
        settings=settings,
        keyring=keyring,
        llm_client_factory=lambda **_kw: _DagMockLlmClient(),
    )
    prep = await orch.prepare_dag_run(
        user_id=user.id,
        query_text="Run full portfolio analysis.",
        portfolio_id=port.id,
    )
    res = await orch.execute_prepared_dag(prep)
    assert res.status == "completed", (
        res.verdict,
        {k: (v.status, v.error_code, v.error_summary) for k, v in res.node_outcomes.items() if v.status != "completed"},
    )
    assert res.verdict is not None
    assert res.verdict.verdict == "approved"
    assert res.recommendation_sha256 is not None

    async with factory() as db:
        nodes = (
            await db.execute(
                select(SpecialistNodeRun).where(SpecialistNodeRun.research_run_id == prep.run.id)
            )
        ).scalars().all()
        assert len(nodes) == 13
        assert all(n.status == "completed" for n in nodes)
        verdict_row = (
            await db.execute(
                select(ReviewerVerdict).where(ReviewerVerdict.research_run_id == prep.run.id)
            )
        ).scalar_one()
        assert verdict_row.verdict == "approved"

    # 2) Ungrounded prose in synthesis forces deterministic downgrade even if LLM says approved
    orch_bad = DagResearchOrchestrator(
        session_factory=factory,
        settings=settings,
        keyring=keyring,
        llm_client_factory=lambda **_kw: _DagMockLlmClient(
            inject_ungrounded_prose_in_synth=True, reviewer_verdict="approved"
        ),
    )
    prep2 = await orch_bad.prepare_dag_run(
        user_id=user.id,
        query_text="Check deterministic downgrade.",
        portfolio_id=port.id,
    )
    res2 = await orch_bad.execute_prepared_dag(prep2)
    assert res2.status == "degraded"
    assert res2.verdict is not None
    assert res2.verdict.verdict == "rejected_unverified"


@pytest.mark.asyncio
async def test_c1_evidence_rejects_after_cancel_and_failure_isolation_pg(
    db_engine: AsyncEngine,
) -> None:
    await _reset_c1_tables(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    settings = _make_settings(db_engine)
    keyring = KeyringSecretCipher({1: settings.encryption_master_key.get_secret_value()}, primary_version=1)
    user, port = await _seed_owner_and_portfolio(factory)

    # 1) Non-critical Tier 2 failure does not cancel unrelated nodes; isolated child cancel leaves parent running
    orch = DagResearchOrchestrator(
        session_factory=factory,
        settings=settings,
        keyring=keyring,
        llm_client_factory=lambda **_kw: _DagMockLlmClient(
            fail_agent="crypto_vda_specialist",
            cancel_agent="indian_equity_specialist",
        ),
    )
    prep = await orch.prepare_dag_run(
        user_id=user.id,
        query_text="Test failure and isolated child cancel.",
        portfolio_id=port.id,
    )
    res = await orch.execute_prepared_dag(prep)
    assert res.node_outcomes["crypto_vda_specialist"].status == "failed"
    assert res.node_outcomes["indian_equity_specialist"].status == "cancelled"
    # Parent did NOT become cancelled from isolated child CancelledError
    assert res.status == "degraded"

    # 2) Evidence write after parent cancellation is rejected under FOR UPDATE lock
    prep_cancel = await orch.prepare_dag_run(
        user_id=user.id,
        query_text="Cancel before evidence.",
        portfolio_id=port.id,
    )
    _, won = await orch.cancel_dag_run(run_id=prep_cancel.run.id, user_id=user.id)
    assert won is True
    async with factory() as db:
        with pytest.raises(EvidenceValidationError, match="non-running"):
            await EvidenceLedgerService(db).record_evidence(
                user_id=user.id,
                research_run_id=prep_cancel.run.id,
                tool_name="get_portfolio_holdings",
                source_type="positions",
                source_ref=f"portfolio:{port.id}",
                raw_payload={"holdings": []},
            )
        evs = (
            await db.execute(
                select(EvidenceLedgerEntry).where(
                    EvidenceLedgerEntry.research_run_id == prep_cancel.run.id
                )
            )
        ).scalars().all()
        assert evs == []


@pytest.mark.asyncio
async def test_c1_timeouts_parent_cancel_and_stale_recovery_pg(db_engine: AsyncEngine) -> None:
    await _reset_c1_tables(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    settings = _make_settings(db_engine)
    keyring = KeyringSecretCipher({1: settings.encryption_master_key.get_secret_value()}, primary_version=1)
    user, port = await _seed_owner_and_portfolio(factory)

    # 1) Node timeout on optional specialist does not cancel unrelated nodes
    orch_nt = DagResearchOrchestrator(
        session_factory=factory,
        settings=settings,
        keyring=keyring,
        llm_client_factory=lambda **_kw: _DagMockLlmClient(
            delay_by_agent={"crypto_vda_specialist": 0.6}
        ),
    )
    prep_nt = await orch_nt.prepare_dag_run(
        user_id=user.id,
        query_text="Node timeout test.",
        portfolio_id=port.id,
        node_timeout_seconds=0.25,
        global_timeout_seconds=10.0,
    )
    res_nt = await orch_nt.execute_prepared_dag(prep_nt)
    assert res_nt.node_outcomes["crypto_vda_specialist"].status == "failed"
    assert res_nt.node_outcomes["crypto_vda_specialist"].error_code == "NODE_TIMEOUT"
    assert res_nt.node_outcomes["portfolio_risk_analyst"].status == "completed"
    assert res_nt.status == "degraded"

    # 2) Global timeout aborts DAG and marks parent failed (DAG_TIMEOUT)
    orch_gt = DagResearchOrchestrator(
        session_factory=factory,
        settings=settings,
        keyring=keyring,
        llm_client_factory=lambda **_kw: _DagMockLlmClient(
            delay_by_agent={"indian_equity_specialist": 1.0}
        ),
    )
    prep_gt = await orch_gt.prepare_dag_run(
        user_id=user.id,
        query_text="Global timeout test.",
        portfolio_id=port.id,
        node_timeout_seconds=5.0,
        global_timeout_seconds=0.08,
    )
    res_gt = await orch_gt.execute_prepared_dag(prep_gt)
    assert res_gt.status == "failed"
    assert res_gt.error_code == "DAG_TIMEOUT"

    # 3) Parent external cancellation while TaskGroup is active
    orch_ext = DagResearchOrchestrator(
        session_factory=factory,
        settings=settings,
        keyring=keyring,
        llm_client_factory=lambda **_kw: _DagMockLlmClient(
            delay_by_agent={"indian_equity_specialist": 1.0}
        ),
    )
    prep_ext = await orch_ext.prepare_dag_run(
        user_id=user.id,
        query_text="External cancel test.",
        portfolio_id=port.id,
    )
    task = asyncio.create_task(orch_ext.execute_prepared_dag(prep_ext))
    await asyncio.sleep(0.08)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with factory() as db:
        parent_row = (
            await db.execute(select(ResearchRun).where(ResearchRun.id == prep_ext.run.id))
        ).scalar_one()
        assert parent_row.status == "cancelled"

    # 4) Stale recovery preserves already-completed nodes and recovers running/pending nodes
    prep_stale = await orch_nt.prepare_dag_run(
        user_id=user.id,
        query_text="Stale DAG recovery test.",
        portfolio_id=port.id,
    )
    async with factory() as db:
        await db.execute(
            text(
                "UPDATE research_runs SET created_at = :old WHERE id = :rid"
            ),
            {"old": datetime.now(UTC) - timedelta(minutes=10), "rid": prep_stale.run.id},
        )
        await db.execute(
            text(
                "UPDATE specialist_node_runs SET status = 'completed', output_json = '{}'::jsonb, "
                "output_sha256 = :sha WHERE research_run_id = :rid AND agent_code = 'portfolio_holdings_analyst'"
            ),
            {"sha": "a" * 64, "rid": prep_stale.run.id},
        )
        await db.execute(
            text(
                "UPDATE specialist_node_runs SET status = 'running', started_at = :now "
                "WHERE research_run_id = :rid AND agent_code = 'indian_equity_specialist'"
            ),
            {"now": datetime.now(UTC), "rid": prep_stale.run.id},
        )
        await db.commit()

    recovered = await orch_nt.recover_stale_running_dag_runs(max_age_seconds=300.0)
    assert recovered == 1
    async with factory() as db:
        rows = (
            await db.execute(
                select(SpecialistNodeRun).where(SpecialistNodeRun.research_run_id == prep_stale.run.id)
            )
        ).scalars().all()
        by_code = {r.agent_code: r.status for r in rows}
        assert by_code["portfolio_holdings_analyst"] == "completed"
        assert by_code["indian_equity_specialist"] == "failed"
        assert by_code["independent_reviewer"] == "cancelled"
