"""PostgreSQL 18 integration tests for Stage C1: 13-node DAG, fencing, evidence, & recovery."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher
from app.ai_core.dag.capabilities import (
    HumanLegalReviewDecision,
    VdaLegalVerificationService,
    build_dag_read_only_tool_registry,
)
from app.ai_core.dag.executor import (
    DagResearchOrchestrator,
)
from app.ai_core.errors import EvidenceValidationError, ToolFirewallError
from app.ai_core.evidence import EvidenceLedgerService
from app.ai_core.llm.base import LlmRequest, LlmResponse, LlmUsage
from app.ai_core.tools.firewall import ToolFirewall
from app.ai_core.tools.registry import ToolExecutionContext
from app.api.deps import AuthenticatedContext
from app.config.settings import Settings
from app.core.exceptions import AuthorizationError
from app.core.security import hash_password
from app.db.models.accounting import (
    Account,
    AssetCategory,
    ExternalImport,
    FinancialInstrument,
    ImportRecord,
    Portfolio,
    PositionSnapshot,
    Transaction,
    TransactionEntry,
)
from app.db.models.ai_core import (
    EvidenceLedgerEntry,
    ResearchRun,
    ReviewerVerdict,
    SpecialistNodeRun,
)
from app.db.models.user import AuthSession, User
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
                "position_snapshots, transaction_entries, transactions, "
                "import_records, external_imports, "
                "financial_instruments, accounts, portfolios, "
                "audit_events, auth_sessions, users "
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


@pytest.mark.asyncio
async def test_c1_rev1_market_value_concentration_vda_provenance_and_cancel_dag_run_pg(
    db_engine: AsyncEngine,
) -> None:
    """Verify C-38 (DB-backed VDA), C-39 (market value & equity-only flag), and C-40 (cancel_dag_run)."""
    await _reset_c1_tables(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    settings = _make_settings(db_engine)
    keyring = KeyringSecretCipher(
        {1: settings.encryption_master_key.get_secret_value()}, primary_version=1
    )
    user, port = await _seed_owner_and_portfolio(factory)

    async with factory() as db:
        acct = Account(
            user_id=user.id,
            portfolio_id=port.id,
            account_type="demat_equity",
            institution_name="Zerodha",
            label="Primary",
            base_currency="INR",
        )
        cat_eq = (
            await db.execute(
                select(AssetCategory).where(AssetCategory.asset_group == "equity").limit(1)
            )
        ).scalar_one()
        cat_vda = (
            await db.execute(
                select(AssetCategory).where(AssetCategory.asset_group == "crypto").limit(1)
            )
        ).scalar_one()
        db.add(acct)
        await db.flush()

        eq_inst = FinancialInstrument(
            canonical_symbol="RELIANCE",
            name="Reliance Industries",
            category_id=cat_eq.id,
            exchange_code="NSE",
            currency="INR",
            allows_fractional=False,
            quantity_scale=0,
            valuation_basis="market_close",
        )
        vda_inst = FinancialInstrument(
            canonical_symbol="BTC",
            name="Bitcoin",
            category_id=cat_vda.id,
            exchange_code="CRYPTO",
            currency="INR",
            allows_fractional=True,
            quantity_scale=8,
            valuation_basis="market_close",
        )
        missing_inst = FinancialInstrument(
            canonical_symbol="UNPRICED",
            name="Unpriced Equity",
            category_id=cat_eq.id,
            exchange_code="NSE",
            currency="INR",
            allows_fractional=False,
            quantity_scale=0,
            valuation_basis="market_close",
        )
        db.add_all([eq_inst, vda_inst, missing_inst])
        await db.flush()

        now_utc = datetime.now(UTC)
        db.add_all(
            [
                PositionSnapshot(
                    user_id=user.id,
                    portfolio_id=port.id,
                    account_id=acct.id,
                    instrument_id=eq_inst.id,
                    as_of_date=date(2026, 3, 31),
                    is_latest=True,
                    quantity=Decimal("10"),
                    avg_cost_native=Decimal("1"),
                    avg_cost_base=Decimal("1"),
                    cost_basis_native=Decimal("10"),
                    cost_basis_base=Decimal("10"),
                    native_currency="INR",
                    base_currency="INR",
                    market_price_native=Decimal("800"),
                    market_value_native=Decimal("8000"),
                    market_value_base=Decimal("8000"),
                    freshness_status="FRESH",
                    valuation_status="COMPLETE",
                    recomputed_at=now_utc,
                ),
                PositionSnapshot(
                    user_id=user.id,
                    portfolio_id=port.id,
                    account_id=acct.id,
                    instrument_id=vda_inst.id,
                    as_of_date=date(2026, 3, 31),
                    is_latest=True,
                    quantity=Decimal("1"),
                    avg_cost_native=Decimal("5000"),
                    avg_cost_base=Decimal("5000"),
                    cost_basis_native=Decimal("5000"),
                    cost_basis_base=Decimal("5000"),
                    native_currency="INR",
                    base_currency="INR",
                    market_price_native=Decimal("2000"),
                    market_value_native=Decimal("2000"),
                    market_value_base=Decimal("2000"),
                    freshness_status="FRESH",
                    valuation_status="COMPLETE",
                    recomputed_at=now_utc,
                ),
                PositionSnapshot(
                    user_id=user.id,
                    portfolio_id=port.id,
                    account_id=acct.id,
                    instrument_id=missing_inst.id,
                    as_of_date=date(2026, 3, 31),
                    is_latest=True,
                    quantity=Decimal("10"),
                    avg_cost_native=Decimal("99999"),
                    avg_cost_base=Decimal("99999"),
                    cost_basis_native=Decimal("999990"),
                    cost_basis_base=Decimal("999990"),
                    native_currency="INR",
                    base_currency="INR",
                    market_price_native=None,
                    market_value_native=None,
                    market_value_base=None,
                    freshness_status="MISSING",
                    valuation_status="INCOMPLETE",
                    recomputed_at=now_utc,
                ),
            ]
        )
        await db.commit()

    orch = DagResearchOrchestrator(
        session_factory=factory,
        settings=settings,
        keyring=keyring,
        llm_client_factory=lambda **_kw: _DagMockLlmClient(
            delay_by_agent={"indian_equity_specialist": 5.0}
        ),
    )
    prep_tools = await orch.prepare_dag_run(
        user_id=user.id, query_text="Check tools.", portfolio_id=port.id
    )
    async with factory() as db:
        reg = build_dag_read_only_tool_registry(db)
        fw = ToolFirewall(
            db=db,
            registry=reg,
            allowed_tools=frozenset({"dag_portfolio_breakdown", "dag_vda_194s_assessment"}),
            evidence_session_factory=factory,
        )
        ctx = ToolExecutionContext(
            user_id=user.id, portfolio_id=port.id, research_run_id=prep_tools.run.id
        )

        # C-42: With missing position UNPRICED, concentration/HHI must be unavailable (NOT 80%!)
        bd = (await fw.invoke(ctx=ctx, tool_name="dag_portfolio_breakdown", raw_args={})).sanitized_payload
        assert bd["concentration_status"] == "unavailable"
        assert bd["hhi_concentration"] is None
        assert bd["concentration_flags"] == []
        assert bd["incomplete_positions"] == ["UNPRICED"]
        assert Decimal(bd["valued_subtotal_inr"]) == Decimal("10000")
        assert any("UNPRICED" in lim for lim in bd["limitations"])

        # C-38: Fabricated model records rejected by ToolFirewall; empty DB -> indeterminate
        with pytest.raises(ToolFirewallError):
            await fw.invoke(
                ctx=ctx,
                tool_name="dag_vda_194s_assessment",
                raw_args={"financial_year": "FY 2025-26", "records": [{"txn_type": "vda_sale"}]},
            )
        vda_res = (
            await fw.invoke(
                ctx=ctx,
                tool_name="dag_vda_194s_assessment",
                raw_args={"financial_year": "FY 2025-26"},
            )
        ).sanitized_payload
        assert vda_res["tds_applicable"] is None

    # Now remove UNPRICED position so all holdings are complete -> 80% RELIANCE flagged, BTC not flagged
    async with factory() as db:
        await db.execute(
            text("DELETE FROM position_snapshots WHERE freshness_status = 'MISSING'")
        )
        await db.commit()
    async with factory() as db:
        reg2 = build_dag_read_only_tool_registry(db)
        fw2 = ToolFirewall(
            db=db,
            registry=reg2,
            allowed_tools=frozenset({"dag_portfolio_breakdown"}),
            evidence_session_factory=factory,
        )
        bd2 = (await fw2.invoke(ctx=ctx, tool_name="dag_portfolio_breakdown", raw_args={})).sanitized_payload
        assert bd2["concentration_status"] == "complete"
        assert Decimal(bd2["total_market_value_inr"]) == Decimal("10000")
        assert len(bd2["concentration_flags"]) == 1
        assert bd2["concentration_flags"][0]["symbol"] == "RELIANCE"
        assert bd2["concentration_flags"][0]["weight_pct"] == "80.00"

    # C-43: Separate OS process cancellation via subprocess sharing PostgreSQL
    import subprocess
    import sys

    prep_c43 = await orch.prepare_dag_run(
        user_id=user.id, query_text="Cross-process cancel.", portfolio_id=port.id
    )
    run_task = asyncio.create_task(orch.execute_prepared_dag(prep_c43))
    await asyncio.sleep(0.15)

    db_url = db_engine.url.render_as_string(hide_password=False)
    cancel_script = "\n".join(
        [
            "import asyncio, uuid",
            "from app.config.settings import Settings",
            "from app.db.session import init_db, dispose_db",
            "from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher",
            "from app.ai_core.dag.executor import DagResearchOrchestrator",
            "async def main():",
            f"    s = Settings(database_url={db_url!r}, encryption_master_key={settings.encryption_master_key.get_secret_value()!r}, jwt_secret_key={'j'*32!r})",
            "    _, sf = init_db(s)",
            "    kr = KeyringSecretCipher({1: s.encryption_master_key.get_secret_value()}, primary_version=1)",
            "    o = DagResearchOrchestrator(session_factory=sf, settings=s, keyring=kr)",
            f"    st, won = await o.cancel_dag_run(run_id=uuid.UUID({str(prep_c43.run.id)!r}), user_id=uuid.UUID({str(user.id)!r}))",
            "    await dispose_db()",
            "    assert won and st == 'cancelled', (won, st)",
            "asyncio.run(main())",
        ]
    )
    proc = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", cancel_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run_task, timeout=2.0)

    async with factory() as db:
        nodes = (
            await db.execute(
                select(SpecialistNodeRun).where(
                    SpecialistNodeRun.research_run_id == prep_c43.run.id
                )
            )
        ).scalars().all()
        assert len(nodes) == 13
        assert all(n.status != "running" for n in nodes)
        assert any(n.status == "completed" for n in nodes)
        assert any(n.status == "cancelled" for n in nodes)


@pytest.mark.asyncio
async def test_c1_rev2_import_record_194s_evidence_and_stale_snapshot_pg(
    db_engine: AsyncEngine,
) -> None:
    """C-44: Real ImportRecord.normalized_json path & C-42 STALE snapshot exclusion."""
    await _reset_c1_tables(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    settings = _make_settings(db_engine)
    keyring = KeyringSecretCipher(
        {1: settings.encryption_master_key.get_secret_value()}, primary_version=1
    )
    user, port = await _seed_owner_and_portfolio(factory)

    issuer_hmac_key = b"test-issuer-hmac-key-32-bytes-01"
    raw_facts = {
        "txn_type": "vda_sale",
        "beneficial_ownership_changed": True,
        "transferor": "Alice",
        "transferee": "Bob",
        "legal_payer": "Bob",
        "legal_payee": "Alice",
        "payer_classification": "other",
        "payee_residency": "resident",
        "consideration_paid_or_payable_inr": "25000",
    }
    canonical_facts_bytes = json.dumps(
        raw_facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    legal_facts_doc = {
        "legal_facts": raw_facts,
        "issuer_hmac_sha256": hmac.new(
            issuer_hmac_key, canonical_facts_bytes, hashlib.sha256
        ).hexdigest(),
    }
    review_decision = HumanLegalReviewDecision(
        document_authenticity_confirmed=True,
        reviewed_evidence_summary="Verified signed CoinDCX contract note & settlement ledger.",
        confirmed_facts=raw_facts,
    )
    doc_bytes = json.dumps(legal_facts_doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    doc_sha = hashlib.sha256(doc_bytes).hexdigest()

    async with factory() as db:
        verifier_user = User(
            email=f"ca_{uuid.uuid4().hex[:8]}@example.com",
            display_name="Independent CA Verifier",
            password_hash=hash_password("StrongPass123!"),
            role="owner",
            is_active=True,
        )
        db.add(verifier_user)
        await db.flush()
        verifier_sess = AuthSession(
            user_id=verifier_user.id,
            refresh_token_hash=uuid.uuid4().hex,
            expires_at=datetime.now(UTC) + timedelta(hours=2),
        )
        owner_sess = AuthSession(
            user_id=user.id,
            refresh_token_hash=uuid.uuid4().hex,
            expires_at=datetime.now(UTC) + timedelta(hours=2),
        )
        db.add_all([verifier_sess, owner_sess])
        await db.flush()

        acct = Account(
            user_id=user.id,
            portfolio_id=port.id,
            account_type="crypto_exchange",
            institution_name="CoinDCX",
            label="VDA",
            base_currency="INR",
        )
        cat_vda = (
            await db.execute(
                select(AssetCategory).where(AssetCategory.asset_group == "crypto").limit(1)
            )
        ).scalar_one()
        db.add(acct)
        await db.flush()

        btc = FinancialInstrument(
            canonical_symbol="BTC",
            name="Bitcoin",
            category_id=cat_vda.id,
            exchange_code="CRYPTO",
            currency="INR",
            allows_fractional=True,
            quantity_scale=8,
            valuation_basis="spot_24x7",
        )
        db.add(btc)
        await db.flush()

        # STALE snapshot must force concentration_status='unavailable'
        db.add(
            PositionSnapshot(
                user_id=user.id,
                portfolio_id=port.id,
                account_id=acct.id,
                instrument_id=btc.id,
                as_of_date=date(2026, 3, 31),
                is_latest=True,
                quantity=Decimal("1"),
                avg_cost_native=Decimal("1000"),
                avg_cost_base=Decimal("1000"),
                cost_basis_native=Decimal("1000"),
                cost_basis_base=Decimal("1000"),
                native_currency="INR",
                base_currency="INR",
                market_price_native=Decimal("2000"),
                market_value_native=Decimal("2000"),
                market_value_base=Decimal("2000"),
                freshness_status="STALE",
                valuation_status="COMPLETE",
                recomputed_at=datetime.now(UTC),
            )
        )

        # 1) Committed ImportRecord with verified legal evidence -> qualifies
        imp = ExternalImport(
            user_id=user.id,
            portfolio_id=port.id,
            account_id=acct.id,
            source_type="broker_sync",
            parser_version="v1",
            file_sha256=doc_sha,
            file_size_bytes=len(doc_bytes),
            status="COMMITTED",
        )
        db.add(imp)
        await db.flush()

        ir_verified = ImportRecord(
            import_id=imp.id,
            user_id=user.id,
            portfolio_id=port.id,
            row_number=1,
            record_kind="transaction",
            raw_payload_encrypted="enc1",
            normalized_json={
                "legal_evidence_verified": True,
                "evidence_document_ref": "doc:vda_contract_1",
                "txn_type": "vda_sale",
                "beneficial_ownership_changed": True,
                "transferor": "Alice",
                "transferee": "Bob",
                "legal_payer": "Bob",
                "legal_payee": "Alice",
                "payer_classification": "other",
                "payee_residency": "resident",
                "consideration_paid_or_payable_inr": "25000",
            },
            status="COMMITTED",
        )
        db.add(ir_verified)
        await db.flush()

        tx_verified = Transaction(
            user_id=user.id,
            portfolio_id=port.id,
            account_id=acct.id,
            import_id=imp.id,
            import_record_id=ir_verified.id,
            txn_type="SELL",
            trade_date=date(2025, 7, 15),
            settlement_date=date(2025, 7, 15),
            settlement_status="CONFIRMED",
            effective_at=datetime(2025, 7, 15, 10, 0, tzinfo=UTC),
            currency="INR",
            base_currency="INR",
            fx_rate_to_base=Decimal("1"),
            gross_amount=Decimal("25000"),
            net_amount=Decimal("25000"),
            source_type="broker_sync",
            sequence_no=1,
            dedup_hash="d1" + "0" * 62,
            created_txid=1,
        )
        db.add(tx_verified)
        await db.flush()
        ir_verified.posted_txn_id = tx_verified.id
        db.add_all(
            [
                TransactionEntry(
                    transaction_id=tx_verified.id,
                    line_no=1,
                    entry_account_type="ASSET_POSITION",
                    direction="CREDIT",
                    instrument_id=btc.id,
                    quantity=Decimal("1"),
                    currency="INR",
                    fx_rate_to_base=Decimal("1"),
                    amount=Decimal("25000"),
                    base_currency="INR",
                    base_amount=Decimal("25000"),
                ),
                TransactionEntry(
                    transaction_id=tx_verified.id,
                    line_no=2,
                    entry_account_type="CASH",
                    direction="DEBIT",
                    instrument_id=None,
                    quantity=Decimal("0"),
                    currency="INR",
                    fx_rate_to_base=Decimal("1"),
                    amount=Decimal("25000"),
                    base_currency="INR",
                    base_amount=Decimal("25000"),
                ),
            ]
        )
        await db.commit()

    orch = DagResearchOrchestrator(
        session_factory=factory, settings=settings, keyring=keyring
    )
    prep = await orch.prepare_dag_run(
        user_id=user.id, query_text="Verify ImportRecord 194S.", portfolio_id=port.id
    )
    verifier_settings = Settings(
        database_url=settings.database_url,
        encryption_master_key=settings.encryption_master_key.get_secret_value(),
        jwt_secret_key="j" * 32,
        vda_authorized_verifier_ids=str(verifier_user.id),
        vda_trusted_issuer_hmac_keys_json=json.dumps(
            {"coindcx_v1": issuer_hmac_key.decode("utf-8")}
        ),
    )
    owner_ctx = AuthenticatedContext(user=user, session=owner_sess)
    verifier_ctx = AuthenticatedContext(user=verifier_user, session=verifier_sess)

    async with factory() as db:
        reg = build_dag_read_only_tool_registry(
            db, authorized_vda_verifiers=verifier_settings.vda_authorized_verifier_uuids
        )
        fw = ToolFirewall(
            db=db,
            registry=reg,
            allowed_tools=frozenset({"dag_vda_194s_assessment", "dag_portfolio_breakdown"}),
            evidence_session_factory=factory,
        )
        ctx = ToolExecutionContext(
            user_id=user.id, portfolio_id=port.id, research_run_id=prep.run.id
        )

        # C-42: STALE snapshot forces concentration_status='unavailable'
        bd = (await fw.invoke(ctx=ctx, tool_name="dag_portfolio_breakdown", raw_args={})).sanitized_payload
        assert bd["concentration_status"] == "unavailable"
        assert bd["hhi_concentration"] is None

        # C-44 / C-41: Without an immutable AuditEvent attestation, ImportRecord.normalized_json MUST remain indeterminate
        vda_unattested = (
            await fw.invoke(
                ctx=ctx,
                tool_name="dag_vda_194s_assessment",
                raw_args={"financial_year": "FY 2025-26"},
            )
        ).sanitized_payload
        assert vda_unattested["tds_applicable"] is None
        assert vda_unattested["classifications"][0]["classification"] == "indeterminate"

        svc_unauth = VdaLegalVerificationService(db, settings=settings)
        with pytest.raises(AuthorizationError, match="vda_authorized_verifier_ids"):
            await svc_unauth.verify_and_attest(
                auth_ctx=verifier_ctx,
                transaction_id=tx_verified.id,
                document_bytes=doc_bytes,
                review_decision=review_decision,
                trusted_issuer_id="coindcx_v1",
            )

        svc_auth = VdaLegalVerificationService(db, settings=verifier_settings)
        with pytest.raises(AuthorizationError, match="vda_authorized_verifier_ids"):
            await svc_auth.verify_and_attest(
                auth_ctx=owner_ctx,
                transaction_id=tx_verified.id,
                document_bytes=doc_bytes,
                review_decision=review_decision,
                trusted_issuer_id="coindcx_v1",
            )

        with pytest.raises(EvidenceValidationError, match="file_sha256"):
            await svc_auth.verify_and_attest(
                auth_ctx=verifier_ctx,
                transaction_id=tx_verified.id,
                document_bytes=b"WRONG_DOCUMENT_BYTES",
                review_decision=review_decision,
                trusted_issuer_id="coindcx_v1",
            )

        # C-41 adversarial: caller cannot supply their own issuer_hmac_key or untrusted issuer_id
        with pytest.raises(TypeError):
            await svc_auth.verify_and_attest(  # type: ignore[call-arg]
                auth_ctx=verifier_ctx,
                transaction_id=tx_verified.id,
                document_bytes=doc_bytes,
                review_decision=review_decision,
                issuer_hmac_key=issuer_hmac_key,
            )
        with pytest.raises(EvidenceValidationError, match="Untrusted or unconfigured VDA issuer_id"):
            await svc_auth.verify_and_attest(
                auth_ctx=verifier_ctx,
                transaction_id=tx_verified.id,
                document_bytes=doc_bytes,
                review_decision=review_decision,
                trusted_issuer_id="attacker_untrusted_issuer",
            )

        # C-41 adversarial: unconfirmed document authenticity fails even with valid HMAC & hash
        unconfirmed_decision = HumanLegalReviewDecision(
            document_authenticity_confirmed=False,
            reviewed_evidence_summary="Verifier did not confirm authenticity of the document.",
            confirmed_facts=raw_facts,
        )
        with pytest.raises(EvidenceValidationError, match="supporting document authenticity"):
            await svc_auth.verify_and_attest(
                auth_ctx=verifier_ctx,
                transaction_id=tx_verified.id,
                document_bytes=doc_bytes,
                review_decision=unconfirmed_decision,
                trusted_issuer_id="coindcx_v1",
            )

    # Concurrent verification race: exactly ONE succeeds and the second fails (C-41 P2)
    async def _attempt_verify() -> str:
        async with factory() as vdb:
            ae_row = await VdaLegalVerificationService(
                vdb, settings=verifier_settings
            ).verify_and_attest(
                auth_ctx=verifier_ctx,
                transaction_id=tx_verified.id,
                document_bytes=doc_bytes,
                review_decision=review_decision,
                trusted_issuer_id="coindcx_v1",
            )
            await vdb.commit()
            return str(ae_row.id)

    race_res = await asyncio.gather(_attempt_verify(), _attempt_verify(), return_exceptions=True)
    successes = [r for r in race_res if isinstance(r, str)]
    failures = [r for r in race_res if isinstance(r, EvidenceValidationError)]
    assert len(successes) == 1
    assert len(failures) == 1
    ae_id_str = successes[0]

    async with factory() as db:
        reg_after = build_dag_read_only_tool_registry(
            db, authorized_vda_verifiers=verifier_settings.vda_authorized_verifier_uuids
        )
        fw_after = ToolFirewall(
            db=db,
            registry=reg_after,
            allowed_tools=frozenset({"dag_vda_194s_assessment"}),
            evidence_session_factory=factory,
        )
        vda1 = (
            await fw_after.invoke(
                ctx=ctx,
                tool_name="dag_vda_194s_assessment",
                raw_args={"financial_year": "FY 2025-26"},
            )
        ).sanitized_payload
        assert vda1["tds_applicable"] is True
        assert vda1["classifications"][0]["classification"] == "qualifying_transfer_for_consideration"
        assert vda1["classifications"][0]["supporting_evidence_ref"] == ae_id_str

        await db.execute(
            text(
                "UPDATE import_records SET normalized_json = jsonb_set(normalized_json, '{legal_payer}', '\"Mallory\"') "
                "WHERE id = :ir_id"
            ),
            {"ir_id": ir_verified.id},
        )
        await db.commit()

    async with factory() as db:
        reg_tamper = build_dag_read_only_tool_registry(
            db, authorized_vda_verifiers=verifier_settings.vda_authorized_verifier_uuids
        )
        fw_tamper = ToolFirewall(
            db=db,
            registry=reg_tamper,
            allowed_tools=frozenset({"dag_vda_194s_assessment"}),
            evidence_session_factory=factory,
        )
        vda_tampered = (
            await fw_tamper.invoke(
                ctx=ctx,
                tool_name="dag_vda_194s_assessment",
                raw_args={"financial_year": "FY 2025-26"},
            )
        ).sanitized_payload
        assert vda_tampered["tds_applicable"] is None
        assert vda_tampered["classifications"][0]["classification"] == "indeterminate"

    # 2) Add an uncorroborated manual transaction -> forces indeterminate (tds_applicable=None)
    async with factory() as db:
        tx_manual = Transaction(
            user_id=user.id,
            portfolio_id=port.id,
            account_id=acct.id,
            txn_type="SELL",
            trade_date=date(2025, 8, 1),
            settlement_date=date(2025, 8, 1),
            settlement_status="CONFIRMED",
            effective_at=datetime(2025, 8, 1, 10, 0, tzinfo=UTC),
            currency="INR",
            base_currency="INR",
            fx_rate_to_base=Decimal("1"),
            gross_amount=Decimal("15000"),
            net_amount=Decimal("15000"),
            source_type="manual",
            sequence_no=2,
            dedup_hash="d2" + "0" * 62,
            created_txid=2,
            metadata_json={"beneficial_ownership_changed": True, "legal_payer": "Fake"},
        )
        db.add(tx_manual)
        await db.flush()
        db.add_all(
            [
                TransactionEntry(
                    transaction_id=tx_manual.id,
                    line_no=1,
                    entry_account_type="ASSET_POSITION",
                    direction="CREDIT",
                    instrument_id=btc.id,
                    quantity=Decimal("1"),
                    currency="INR",
                    fx_rate_to_base=Decimal("1"),
                    amount=Decimal("15000"),
                    base_currency="INR",
                    base_amount=Decimal("15000"),
                ),
                TransactionEntry(
                    transaction_id=tx_manual.id,
                    line_no=2,
                    entry_account_type="CASH",
                    direction="DEBIT",
                    instrument_id=None,
                    quantity=Decimal("0"),
                    currency="INR",
                    fx_rate_to_base=Decimal("1"),
                    amount=Decimal("15000"),
                    base_currency="INR",
                    base_amount=Decimal("15000"),
                ),
            ]
        )
        await db.commit()

    async with factory() as db:
        reg2 = build_dag_read_only_tool_registry(db)
        fw2 = ToolFirewall(
            db=db,
            registry=reg2,
            allowed_tools=frozenset({"dag_vda_194s_assessment"}),
            evidence_session_factory=factory,
        )
        vda2 = (
            await fw2.invoke(
                ctx=ctx,
                tool_name="dag_vda_194s_assessment",
                raw_args={"financial_year": "FY 2025-26"},
            )
        ).sanitized_payload
        assert vda2["tds_applicable"] is None
        assert any(c["classification"] == "indeterminate" for c in vda2["classifications"])

    # 3) C-41 adversarial: valid file_sha256 & valid HMAC, but fabricated/contradictory assertions
    bad_facts = {
        "txn_type": "vda_sale",
        "beneficial_ownership_changed": True,
        "transferor": "Alice",
        "transferee": "Bob",
        "legal_payer": "Alice",
        "legal_payee": "Alice",
        "payer_classification": "other",
        "payee_residency": "resident",
        "consideration_paid_or_payable_inr": "12000",
    }
    bad_canonical = json.dumps(
        bad_facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    bad_doc = {
        "legal_facts": bad_facts,
        "issuer_hmac_sha256": hmac.new(
            issuer_hmac_key, bad_canonical, hashlib.sha256
        ).hexdigest(),
    }
    bad_doc_bytes = json.dumps(bad_doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    bad_doc_sha = hashlib.sha256(bad_doc_bytes).hexdigest()
    bad_decision = HumanLegalReviewDecision(
        document_authenticity_confirmed=True,
        reviewed_evidence_summary="Reviewed document with contradictory payer/payee.",
        confirmed_facts=bad_facts,
    )
    async with factory() as db:
        imp_bad = ExternalImport(
            user_id=user.id,
            portfolio_id=port.id,
            account_id=acct.id,
            source_type="broker_sync",
            parser_version="v1",
            file_sha256=bad_doc_sha,
            file_size_bytes=len(bad_doc_bytes),
            status="COMMITTED",
        )
        db.add(imp_bad)
        await db.flush()
        ir_bad = ImportRecord(
            import_id=imp_bad.id,
            user_id=user.id,
            portfolio_id=port.id,
            row_number=1,
            record_kind="transaction",
            raw_payload_encrypted="enc_bad",
            normalized_json=bad_facts,
            status="COMMITTED",
        )
        db.add(ir_bad)
        await db.flush()
        tx_bad = Transaction(
            user_id=user.id,
            portfolio_id=port.id,
            account_id=acct.id,
            import_id=imp_bad.id,
            import_record_id=ir_bad.id,
            txn_type="SELL",
            trade_date=date(2025, 8, 5),
            settlement_date=date(2025, 8, 5),
            settlement_status="CONFIRMED",
            effective_at=datetime(2025, 8, 5, 10, 0, tzinfo=UTC),
            currency="INR",
            base_currency="INR",
            fx_rate_to_base=Decimal("1"),
            gross_amount=Decimal("12000"),
            net_amount=Decimal("12000"),
            source_type="broker_sync",
            sequence_no=3,
            dedup_hash="d3" + "0" * 62,
            created_txid=3,
        )
        db.add(tx_bad)
        await db.flush()
        ir_bad.posted_txn_id = tx_bad.id
        db.add_all(
            [
                TransactionEntry(
                    transaction_id=tx_bad.id,
                    line_no=1,
                    entry_account_type="ASSET_POSITION",
                    direction="CREDIT",
                    instrument_id=btc.id,
                    quantity=Decimal("1"),
                    currency="INR",
                    fx_rate_to_base=Decimal("1"),
                    amount=Decimal("12000"),
                    base_currency="INR",
                    base_amount=Decimal("12000"),
                ),
                TransactionEntry(
                    transaction_id=tx_bad.id,
                    line_no=2,
                    entry_account_type="CASH",
                    direction="DEBIT",
                    instrument_id=None,
                    quantity=Decimal("0"),
                    currency="INR",
                    fx_rate_to_base=Decimal("1"),
                    amount=Decimal("12000"),
                    base_currency="INR",
                    base_amount=Decimal("12000"),
                ),
            ]
        )
        await db.commit()

        with pytest.raises(EvidenceValidationError, match="contradictory"):
            await VdaLegalVerificationService(db, settings=verifier_settings).verify_and_attest(
                auth_ctx=verifier_ctx,
                transaction_id=tx_bad.id,
                document_bytes=bad_doc_bytes,
                review_decision=bad_decision,
                trusted_issuer_id="coindcx_v1",
            )

    # 4) C-41 adversarial: document signed with an attacker-chosen key fails against server key
    attacker_key = b"attacker-chosen-key-not-in-server-settings"
    forged_doc = {
        "legal_facts": bad_facts,
        "issuer_hmac_sha256": hmac.new(
            attacker_key, bad_canonical, hashlib.sha256
        ).hexdigest(),
    }
    forged_bytes = json.dumps(forged_doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    forged_sha = hashlib.sha256(forged_bytes).hexdigest()
    async with factory() as db:
        imp_forged = ExternalImport(
            user_id=user.id,
            portfolio_id=port.id,
            account_id=acct.id,
            source_type="broker_sync",
            parser_version="v1",
            file_sha256=forged_sha,
            file_size_bytes=len(forged_bytes),
            status="COMMITTED",
        )
        db.add(imp_forged)
        await db.flush()
        ir_forged = ImportRecord(
            import_id=imp_forged.id,
            user_id=user.id,
            portfolio_id=port.id,
            row_number=1,
            record_kind="transaction",
            raw_payload_encrypted="enc_forged",
            normalized_json=bad_facts,
            status="COMMITTED",
        )
        db.add(ir_forged)
        await db.flush()
        tx_forged = Transaction(
            user_id=user.id,
            portfolio_id=port.id,
            account_id=acct.id,
            import_id=imp_forged.id,
            import_record_id=ir_forged.id,
            txn_type="SELL",
            trade_date=date(2025, 8, 6),
            settlement_date=date(2025, 8, 6),
            settlement_status="CONFIRMED",
            effective_at=datetime(2025, 8, 6, 10, 0, tzinfo=UTC),
            currency="INR",
            base_currency="INR",
            fx_rate_to_base=Decimal("1"),
            gross_amount=Decimal("12000"),
            net_amount=Decimal("12000"),
            source_type="broker_sync",
            sequence_no=4,
            dedup_hash="d4" + "0" * 62,
            created_txid=4,
        )
        db.add(tx_forged)
        await db.flush()
        ir_forged.posted_txn_id = tx_forged.id
        db.add_all(
            [
                TransactionEntry(
                    transaction_id=tx_forged.id,
                    line_no=1,
                    entry_account_type="ASSET_POSITION",
                    direction="CREDIT",
                    instrument_id=btc.id,
                    quantity=Decimal("1"),
                    currency="INR",
                    fx_rate_to_base=Decimal("1"),
                    amount=Decimal("12000"),
                    base_currency="INR",
                    base_amount=Decimal("12000"),
                ),
                TransactionEntry(
                    transaction_id=tx_forged.id,
                    line_no=2,
                    entry_account_type="CASH",
                    direction="DEBIT",
                    instrument_id=None,
                    quantity=Decimal("0"),
                    currency="INR",
                    fx_rate_to_base=Decimal("1"),
                    amount=Decimal("12000"),
                    base_currency="INR",
                    base_amount=Decimal("12000"),
                ),
            ]
        )
        await db.commit()

        with pytest.raises(EvidenceValidationError, match="issuer_hmac_sha256"):
            await VdaLegalVerificationService(db, settings=verifier_settings).verify_and_attest(
                auth_ctx=verifier_ctx,
                transaction_id=tx_forged.id,
                document_bytes=forged_bytes,
                review_decision=bad_decision,
                trusted_issuer_id="coindcx_v1",
            )
