"""Phase C DagResearchOrchestrator: per-node sessions, fenced lifecycle, & Independent Reviewer."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher
from app.ai_core.dag.capabilities import build_dag_read_only_tool_registry
from app.ai_core.dag.graph import (
    DAG_EDGES,
    SPECIALIST_SPECS,
    SpecialistSpec,
    validate_dag_topology,
)
from app.ai_core.dag.metrics import (
    ReviewerModelOutput,
    ReviewerVerdictOutput,
    SpecialistArtifact,
    SpecialistModelOutput,
    compute_dag_sha256,
    scan_ungrounded_prose_numbers,
    validate_specialist_claims,
)
from app.ai_core.errors import (
    LlmConfigurationError,
    LlmCredentialNotFoundError,
    LlmResponseValidationError,
)
from app.ai_core.evidence import EvidenceLedgerService
from app.ai_core.llm.base import LlmClient, LlmMessage, LlmRequest
from app.ai_core.orchestrator import (
    LlmClientFactory,
    ResearchEventBus,
    default_llm_client_factory,
)
from app.ai_core.skills.registry import SkillRegistry
from app.ai_core.tools.firewall import ToolFirewall
from app.ai_core.tools.registry import ToolExecutionContext, ToolRegistry
from app.ai_core.untrusted import wrap_untrusted_data
from app.config.settings import Settings
from app.core.audit import append_audit_event
from app.core.exceptions import NotFoundError
from app.core.logging import redact_data, redact_text
from app.db.models.accounting import Portfolio
from app.db.models.ai_core import (
    LlmProviderConfig,
    ResearchRun,
    ReviewerVerdict,
    SpecialistNodeRun,
)

MAX_GLOBAL_MODEL_CALLS = 14
MAX_GLOBAL_TOOL_CALLS = 24
RESERVED_SYNTHESIS_REVIEW_CALLS = 4
RESERVED_CRITICAL_TOOL_CALLS = 4
MAX_DAG_CONTEXT_CHARS = 48_000


class DagGlobalTimeoutError(Exception):
    """Raised when the overall DAG wall-clock deadline expires."""


class DagNodeTimeoutError(Exception):
    """Raised when an individual specialist node deadline expires."""


class DagInfrastructureError(Exception):
    """Raised when parent/node DB persistence or infrastructure fails unrecoverably."""


@dataclass(frozen=True)
class NodeOutcome:
    agent_code: str
    status: Literal["completed", "degraded", "failed", "skipped", "cancelled"]
    artifact: SpecialistArtifact | None = None
    error_code: str | None = None
    error_summary: str | None = None
    model_calls: int = 0
    tool_calls: int = 0


@dataclass(frozen=True)
class DagExecutionResult:
    run_id: UUID
    status: Literal["completed", "degraded", "failed", "cancelled"]
    node_outcomes: dict[str, NodeOutcome]
    verdict: ReviewerVerdictOutput | None
    recommendation: dict[str, Any] | None
    recommendation_sha256: str | None
    error_code: str | None = None
    completed_at: datetime | None = None


class _DagBudgetTracker:
    """Coroutine-safe global model/tool call counter with non-transferable reservations."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self.model_calls = 0
        self.tool_calls = 0

    async def try_reserve_model_call(self, *, is_reserved_slot: bool) -> bool:
        async with self._lock:
            cap = (
                MAX_GLOBAL_MODEL_CALLS
                if is_reserved_slot
                else (MAX_GLOBAL_MODEL_CALLS - RESERVED_SYNTHESIS_REVIEW_CALLS)
            )
            if self.model_calls >= cap:
                return False
            self.model_calls += 1
            return True

    async def try_reserve_tool_call(self, *, is_critical_slot: bool) -> bool:
        async with self._lock:
            cap = (
                MAX_GLOBAL_TOOL_CALLS
                if is_critical_slot
                else (MAX_GLOBAL_TOOL_CALLS - RESERVED_CRITICAL_TOOL_CALLS)
            )
            if self.tool_calls >= cap:
                return False
            self.tool_calls += 1
            return True


@dataclass
class PreparedDagRun:
    run: ResearchRun
    node_ids: dict[str, UUID]
    provider_code: str
    config_name: str
    model: str
    endpoint_url: str | None
    global_timeout_seconds: float
    node_timeout_seconds: float
    max_parallel_cloud: int
    cancel_requested: asyncio.Event = field(default_factory=asyncio.Event)


class DagResearchOrchestrator:
    """Phase C 12-specialist DAG + Independent Reviewer orchestrator (Stage C1)."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        keyring: KeyringSecretCipher,
        skill_registry: SkillRegistry | None = None,
        llm_client_factory: LlmClientFactory | None = None,
        tool_registry_factory: Callable[[AsyncSession], ToolRegistry] | None = None,
        edges: dict[str, tuple[tuple[str, bool], ...]] | None = None,
        specs: dict[str, SpecialistSpec] | None = None,
        event_bus: ResearchEventBus | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._keyring = keyring
        self._skill_registry = skill_registry or SkillRegistry()
        self._llm_client_factory = llm_client_factory or default_llm_client_factory
        self._tool_registry_factory = tool_registry_factory or (
            lambda session: build_dag_read_only_tool_registry(
                session,
                authorized_vda_verifiers=settings.vda_authorized_verifier_uuids,
            )
        )
        self._edges = edges or DAG_EDGES
        self._specs = specs or SPECIALIST_SPECS
        self._topo_order = tuple(validate_dag_topology(self._edges, self._specs))
        self._event_bus = event_bus
        self._active_runs: dict[UUID, tuple[asyncio.Task[Any] | None, asyncio.Event]] = {}

    def _emit_dag_event(self, run_id: UUID, event_name: str, data: dict[str, Any]) -> None:
        if self._event_bus is None:
            return
        ch = self._event_bus.get_or_create_channel(run_id, stamp_envelope=True)
        ch.emit_non_terminal({"event": event_name, "data": data})

    def _emit_dag_terminal(self, run_id: UUID, status_name: str, data: dict[str, Any]) -> None:
        if self._event_bus is None:
            return
        ch = self._event_bus.get_or_create_channel(run_id, stamp_envelope=True)
        ch.emit_terminal({"event": status_name, "data": data})

    async def prepare_dag_run(
        self,
        *,
        user_id: UUID,
        query_text: str,
        portfolio_id: UUID | None = None,
        provider_code: str = "ollama",
        config_name: str = "default",
        model: str | None = None,
        global_timeout_seconds: float = 180.0,
        node_timeout_seconds: float = 30.0,
        max_parallel_cloud: int = 4,
    ) -> PreparedDagRun:
        """Persist ResearchRun (execution_mode='dag') and all 13 pending node rows atomically."""
        cleaned_query = query_text.strip()
        if not cleaned_query or len(cleaned_query) > 8000:
            raise LlmConfigurationError("query_text must be between 1 and 8000 characters.")

        async with self._session_factory() as db:
            if portfolio_id is not None:
                port_id = (
                    await db.execute(
                        select(Portfolio.id).where(
                            Portfolio.id == portfolio_id,
                            Portfolio.user_id == user_id,
                        )
                    )
                ).scalar_one_or_none()
                if port_id is None:
                    raise NotFoundError("Portfolio not found.")

            cfg = (
                await db.execute(
                    select(LlmProviderConfig).where(
                        LlmProviderConfig.user_id == user_id,
                        LlmProviderConfig.provider_code == provider_code,
                        LlmProviderConfig.config_name == config_name.strip(),
                    )
                )
            ).scalar_one_or_none()

            if provider_code != "ollama":
                if cfg is None or not cfg.is_active or cfg.encrypted_api_key is None:
                    raise LlmCredentialNotFoundError(
                        f"Active cloud BYOK configuration not found for {provider_code!r}."
                    )
            elif cfg is not None and not cfg.is_active:
                raise LlmConfigurationError(f"Ollama configuration {config_name!r} is inactive.")

            effective_model = (
                model.strip()
                if model and model.strip()
                else (cfg.default_model if cfg is not None else self._settings.ollama_default_model)
            )
            endpoint_url = cfg.endpoint_url if cfg is not None else None
            query_sha = hashlib.sha256(cleaned_query.encode("utf-8")).hexdigest()

            run = ResearchRun(
                user_id=user_id,
                portfolio_id=portfolio_id,
                provider_config_id=cfg.id if cfg is not None else None,
                execution_mode="dag",
                llm_provider=provider_code,
                llm_model=effective_model,
                cloud_egress_used=(provider_code != "ollama"),
                query_text=cleaned_query,
                query_sha256=query_sha,
                status="running",
                stall_triggered=False,
            )
            db.add(run)
            await db.flush()

            node_ids: dict[str, UUID] = {}
            for code in self._topo_order:
                spec = self._specs[code]
                deps = [up for up, _req in self._edges[code]]
                node = SpecialistNodeRun(
                    research_run_id=run.id,
                    user_id=user_id,
                    agent_code=code,
                    tier=spec.tier,
                    status="pending",
                    depends_on_json=deps,
                    evidence_codes_json=[],
                )
                db.add(node)
                await db.flush()
                node_ids[code] = node.id

            await append_audit_event(
                db,
                event_type="dag_research_run_started",
                actor_type="user",
                actor_id=user_id,
                resource_type="research_run",
                resource_id=str(run.id),
                action_metadata={
                    "execution_mode": "dag",
                    "provider_code": provider_code,
                    "model": effective_model,
                    "node_count": len(node_ids),
                },
            )
            await db.commit()
            await db.refresh(run)

        return PreparedDagRun(
            run=run,
            node_ids=node_ids,
            provider_code=provider_code,
            config_name=config_name.strip(),
            model=effective_model,
            endpoint_url=endpoint_url,
            global_timeout_seconds=min(300.0, max(0.05, global_timeout_seconds)),
            node_timeout_seconds=max(0.05, node_timeout_seconds),
            max_parallel_cloud=max(1, max_parallel_cloud),
        )

    async def execute_prepared_dag(self, prepared: PreparedDagRun) -> DagExecutionResult:
        """Execute all 13 DAG nodes with per-node sessions, fenced lifecycle, and single finalizer."""
        run = prepared.run
        budget = _DagBudgetTracker()
        outcomes: dict[str, NodeOutcome] = {}
        verdict_out: ReviewerVerdictOutput | None = None
        final_recommendation: dict[str, Any] | None = None
        cloud_sem = asyncio.Semaphore(prepared.max_parallel_cloud)
        deadline_mono = time.monotonic() + prepared.global_timeout_seconds
        main_task = asyncio.current_task()
        self._active_runs[run.id] = (main_task, prepared.cancel_requested)
        if self._event_bus is not None:
            self._event_bus.register_run_control(run.id, main_task, prepared.cancel_requested)
        watcher_task = asyncio.create_task(
            self._watch_db_cancellation(
                run_id=run.id,
                user_id=run.user_id,
                main_task=main_task,
                cancel_requested=prepared.cancel_requested,
            )
        )

        timeout_cm: asyncio.Timeout | None = None
        try:
            remaining_global = deadline_mono - time.monotonic()
            if remaining_global <= 0:
                raise DagGlobalTimeoutError("Global DAG deadline expired before execution.")

            timeout_cm = asyncio.timeout(remaining_global)
            try:
                async with timeout_cm:
                    await self._run_dag_waves(
                        prepared=prepared,
                        budget=budget,
                        outcomes=outcomes,
                        cloud_sem=cloud_sem,
                        deadline_mono=deadline_mono,
                    )
            except TimeoutError as exc:
                raise DagGlobalTimeoutError("Global DAG deadline expired.") from exc

            # Extract reviewer verdict and final synthesis recommendation
            rev_outcome = outcomes.get("independent_reviewer")
            synth_outcome = outcomes.get("synthesis_strategist")
            if rev_outcome is None or rev_outcome.status in {"failed", "skipped", "cancelled"}:
                final_status, completed_at = await self._finalize_dag_parent(
                    run_id=run.id,
                    user_id=run.user_id,
                    cancel_requested=prepared.cancel_requested,
                    intended_status="failed",
                    recommendation_sha256=None,
                    error_code=rev_outcome.error_code if rev_outcome else "REVIEWER_FAILED",
                    error_summary=rev_outcome.error_summary if rev_outcome else "Independent reviewer failed.",
                )
                return DagExecutionResult(
                    run_id=run.id,
                    status=final_status,
                    node_outcomes=outcomes,
                    verdict=None,
                    recommendation=None,
                    recommendation_sha256=None,
                    error_code=rev_outcome.error_code if rev_outcome else "REVIEWER_FAILED",
                    completed_at=completed_at,
                )

            verdict_out = await self._load_persisted_verdict(run_id=run.id, user_id=run.user_id)
            if verdict_out is None:
                raise DagInfrastructureError("Reviewer verdict missing after reviewer completion.")

            any_node_degraded_or_failed = any(
                o.status in {"degraded", "failed", "skipped", "cancelled"}
                for o in outcomes.values()
            )
            all_clean = (
                verdict_out.verdict == "approved"
                and verdict_out.unverified_claims_count == 0
                and not verdict_out.policy_violations
                and not any_node_degraded_or_failed
            )
            target_status: Literal["completed", "degraded"] = (
                "completed" if all_clean else "degraded"
            )

            synth_art = synth_outcome.artifact if synth_outcome else None
            final_recommendation = redact_data(
                {
                    "summary": synth_art.summary if synth_art else "",
                    "findings": synth_art.findings if synth_art else [],
                    "claims": [c.model_dump(mode="json") for c in synth_art.claims] if synth_art else [],
                    "limitations": synth_art.limitations if synth_art else [],
                    "mandatory_caveats": verdict_out.mandatory_caveats,
                    "reviewer_verdict": verdict_out.verdict,
                }
            )
            rec_sha = compute_dag_sha256(final_recommendation)

            final_status, completed_at = await self._finalize_dag_parent(
                run_id=run.id,
                user_id=run.user_id,
                cancel_requested=prepared.cancel_requested,
                intended_status=target_status,
                recommendation_sha256=rec_sha,
                error_code=None,
                error_summary=None,
            )
            return DagExecutionResult(
                run_id=run.id,
                status=final_status,
                node_outcomes=outcomes,
                verdict=verdict_out,
                recommendation=final_recommendation if final_status in {"completed", "degraded"} else None,
                recommendation_sha256=rec_sha if final_status in {"completed", "degraded"} else None,
                completed_at=completed_at,
            )

        except asyncio.CancelledError:
            prepared.cancel_requested.set()
            await asyncio.shield(
                self._finalize_dag_parent(
                    run_id=run.id,
                    user_id=run.user_id,
                    cancel_requested=prepared.cancel_requested,
                    intended_status="cancelled",
                    recommendation_sha256=None,
                    error_code="RUN_CANCELLED",
                    error_summary="DAG research run cancelled.",
                )
            )
            raise
        except DagGlobalTimeoutError:
            final_status, completed_at = await self._finalize_dag_parent(
                run_id=run.id,
                user_id=run.user_id,
                cancel_requested=prepared.cancel_requested,
                intended_status="failed",
                recommendation_sha256=None,
                error_code="DAG_TIMEOUT",
                error_summary="DAG research run exceeded global timeout.",
            )
            return DagExecutionResult(
                run_id=run.id,
                status=final_status,
                node_outcomes=outcomes,
                verdict=None,
                recommendation=None,
                recommendation_sha256=None,
                error_code="DAG_TIMEOUT",
                completed_at=completed_at,
            )
        except BaseExceptionGroup as eg:
            leaves = self._flatten_exception_group(eg)
            if any(isinstance(x, DagGlobalTimeoutError) for x in leaves) or (
                timeout_cm is not None and timeout_cm.expired()
            ):
                err_code, err_msg = "DAG_TIMEOUT", "DAG research run exceeded global timeout."
            else:
                err_code, err_msg = "DAG_INFRASTRUCTURE_ERROR", "DAG infrastructure failure."
            final_status, completed_at = await self._finalize_dag_parent(
                run_id=run.id,
                user_id=run.user_id,
                cancel_requested=prepared.cancel_requested,
                intended_status="failed",
                recommendation_sha256=None,
                error_code=err_code,
                error_summary=err_msg,
            )
            return DagExecutionResult(
                run_id=run.id,
                status=final_status,
                node_outcomes=outcomes,
                verdict=None,
                recommendation=None,
                recommendation_sha256=None,
                error_code=err_code,
                completed_at=completed_at,
            )
        except DagInfrastructureError as exc:
            final_status, completed_at = await self._finalize_dag_parent(
                run_id=run.id,
                user_id=run.user_id,
                cancel_requested=prepared.cancel_requested,
                intended_status="failed",
                recommendation_sha256=None,
                error_code="DAG_INFRASTRUCTURE_ERROR",
                error_summary=redact_text(str(exc))[:1000],
            )
            return DagExecutionResult(
                run_id=run.id,
                status=final_status,
                node_outcomes=outcomes,
                verdict=None,
                recommendation=None,
                recommendation_sha256=None,
                error_code="DAG_INFRASTRUCTURE_ERROR",
                completed_at=completed_at,
            )
        finally:
            watcher_task.cancel()
            await asyncio.gather(watcher_task, return_exceptions=True)
            self._active_runs.pop(run.id, None)
            if self._event_bus is not None:
                self._event_bus.clear_run_control(run.id, expected_task=main_task)

    async def _watch_db_cancellation(
        self,
        *,
        run_id: UUID,
        user_id: UUID,
        main_task: asyncio.Task[Any] | None,
        cancel_requested: asyncio.Event,
        poll_interval: float = 0.1,
    ) -> None:
        """C-43: Poll persisted ResearchRun.status so cross-process cancel_dag_run terminates execution."""
        consecutive_errors = 0
        while not cancel_requested.is_set():
            await asyncio.sleep(poll_interval)
            try:
                cancelled = await self._is_parent_cancelled(run_id=run_id, user_id=user_id)
                consecutive_errors = 0
                if cancelled:
                    cancel_requested.set()
                    if main_task is not None and not main_task.done():
                        main_task.cancel()
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                consecutive_errors += 1
                if consecutive_errors >= 10:
                    cancel_requested.set()
                    if main_task is not None and not main_task.done():
                        main_task.cancel()
                    raise DagInfrastructureError(
                        f"Cancellation watcher lost DB connectivity: {type(exc).__name__}"
                    ) from exc
                continue

    @staticmethod
    def _flatten_exception_group(eg: BaseExceptionGroup[BaseException]) -> list[BaseException]:
        out: list[BaseException] = []
        for exc in eg.exceptions:
            if isinstance(exc, BaseExceptionGroup):
                out.extend(DagResearchOrchestrator._flatten_exception_group(exc))
            else:
                out.append(exc)
        return out

    async def _run_dag_waves(
        self,
        *,
        prepared: PreparedDagRun,
        budget: _DagBudgetTracker,
        outcomes: dict[str, NodeOutcome],
        cloud_sem: asyncio.Semaphore,
        deadline_mono: float,
    ) -> None:
        """Schedule topological waves of eligible nodes using asyncio.TaskGroup."""
        pending = set(self._topo_order)
        while pending:
            ready = [
                code
                for code in self._topo_order
                if code in pending and all(up in outcomes for up, _req in self._edges[code])
            ]
            if not ready:
                raise DagInfrastructureError("DAG scheduling stalled with unresolvable dependencies.")

            wave_results: dict[str, NodeOutcome] = {}
            async with asyncio.TaskGroup() as tg:
                for code in ready:
                    tg.create_task(
                        self._run_single_node_wrapper(
                            code=code,
                            prepared=prepared,
                            budget=budget,
                            upstream_outcomes=dict(outcomes),
                            cloud_sem=cloud_sem,
                            deadline_mono=deadline_mono,
                            out_map=wave_results,
                        )
                    )
            outcomes.update(wave_results)
            pending.difference_update(ready)

    async def _run_single_node_wrapper(
        self,
        *,
        code: str,
        prepared: PreparedDagRun,
        budget: _DagBudgetTracker,
        upstream_outcomes: dict[str, NodeOutcome],
        cloud_sem: asyncio.Semaphore,
        deadline_mono: float,
        out_map: dict[str, NodeOutcome],
    ) -> None:
        """Check upstream eligibility, fence startup, and isolate node-level failures."""
        node_id = prepared.node_ids[code]
        run = prepared.run

        # Evaluate required/optional upstream states (C-14)
        inherited_degradation = False
        inherited_limitations: list[str] = []
        skip_reason: str | None = None
        for up_code, required in self._edges[code]:
            up_out = upstream_outcomes[up_code]
            if up_out.artifact and up_out.artifact.limitations:
                inherited_limitations.extend(up_out.artifact.limitations)
            if required:
                if up_out.status in {"failed", "skipped", "cancelled"}:
                    skip_reason = f"SKIPPED_UPSTREAM_{up_out.status.upper()}"
                    break
                if up_out.status == "degraded":
                    inherited_degradation = True
                    inherited_limitations.append(
                        f"Inherited degradation from required upstream {up_code!r}."
                    )

        if skip_reason is not None:
            persisted_status = await self._transition_pending_node(
                run_id=run.id,
                user_id=run.user_id,
                node_id=node_id,
                target_status="skipped",
                error_code=skip_reason,
                error_summary=f"Skipped because upstream dependency was {skip_reason.lower()}.",
            )
            out_map[code] = NodeOutcome(
                agent_code=code,
                status=persisted_status,  # type: ignore[arg-type]
                error_code=skip_reason,
            )
            self._emit_dag_event(
                run.id,
                "dag_node_failed",
                {
                    "run_id": str(run.id),
                    "agent_code": code,
                    "tier": self._specs[code].tier,
                    "status": persisted_status,
                    "error_code": skip_reason,
                },
            )
            return

        # C-29: Fence pending -> running against parent status == 'running' under parent lock
        started_status = await self._try_start_node(
            run_id=run.id, user_id=run.user_id, node_id=node_id
        )
        if started_status != "running":
            out_map[code] = NodeOutcome(
                agent_code=code,
                status=started_status,  # type: ignore[arg-type]
                error_code="PARENT_NOT_RUNNING",
            )
            return
        self._emit_dag_event(
            run.id,
            "dag_node_started",
            {
                "run_id": str(run.id),
                "agent_code": code,
                "tier": self._specs[code].tier,
                "status": "running",
            },
        )

        node_start = time.monotonic()
        try:
            remaining_global = deadline_mono - time.monotonic()
            if remaining_global <= 0:
                raise DagGlobalTimeoutError("Global DAG deadline expired.")
            node_budget = min(prepared.node_timeout_seconds, remaining_global)

            try:
                outcome = await asyncio.wait_for(
                    self._execute_node_with_own_session(
                        code=code,
                        prepared=prepared,
                        budget=budget,
                        upstream_outcomes=upstream_outcomes,
                        inherited_degradation=inherited_degradation,
                        inherited_limitations=inherited_limitations,
                        cloud_sem=cloud_sem,
                        node_start=node_start,
                    ),
                    timeout=node_budget,
                )
            except TimeoutError as exc:
                if (
                    remaining_global < prepared.node_timeout_seconds
                    or deadline_mono - time.monotonic() <= 0
                ):
                    raise DagGlobalTimeoutError("Global DAG deadline expired.") from exc
                raise DagNodeTimeoutError(f"Node {code!r} exceeded node timeout.") from exc

            out_map[code] = outcome
            out_sha = (
                compute_dag_sha256(outcome.artifact.model_dump(mode="json"))
                if outcome.artifact is not None
                else None
            )
            self._emit_dag_event(
                run.id,
                "dag_node_completed" if outcome.status in {"completed", "degraded"} else "dag_node_failed",
                {
                    "run_id": str(run.id),
                    "agent_code": code,
                    "tier": self._specs[code].tier,
                    "status": outcome.status,
                    "latency_ms": round((time.monotonic() - node_start) * 1000, 2),
                    "output_sha256": out_sha,
                    "evidence_codes": list(outcome.artifact.evidence_refs)
                    if outcome.artifact is not None
                    else [],
                    "error_code": outcome.error_code,
                },
            )

        except asyncio.CancelledError:
            # C-36: Check cancel_requested / persisted parent status before deciding whether to re-raise
            parent_cancelling = prepared.cancel_requested.is_set()
            if not parent_cancelling:
                parent_cancelling = await self._is_parent_cancelled(
                    run_id=run.id, user_id=run.user_id
                )
            persisted = await self._finalize_node_failure_or_cancel(
                run_id=run.id,
                user_id=run.user_id,
                node_id=node_id,
                target_status="cancelled",
                error_code="RUN_CANCELLED" if parent_cancelling else "NODE_CANCELLED",
                error_summary="Cancelled.",
                latency_ms=round((time.monotonic() - node_start) * 1000, 2),
            )
            if parent_cancelling:
                raise
            out_map[code] = NodeOutcome(
                agent_code=code,
                status=persisted,  # type: ignore[arg-type]
                error_code="NODE_CANCELLED",
            )
        except DagGlobalTimeoutError:
            raise
        except DagInfrastructureError:
            raise
        except DagNodeTimeoutError as exc:
            persisted = await self._finalize_node_failure_or_cancel(
                run_id=run.id,
                user_id=run.user_id,
                node_id=node_id,
                target_status="failed",
                error_code="NODE_TIMEOUT",
                error_summary=str(exc),
                latency_ms=round((time.monotonic() - node_start) * 1000, 2),
            )
            out_map[code] = NodeOutcome(
                agent_code=code,
                status=persisted,  # type: ignore[arg-type]
                error_code="NODE_TIMEOUT",
                error_summary=str(exc),
            )
            self._emit_dag_event(
                run.id,
                "dag_node_failed",
                {
                    "run_id": str(run.id),
                    "agent_code": code,
                    "tier": self._specs[code].tier,
                    "status": persisted,
                    "error_code": "NODE_TIMEOUT",
                },
            )
        except Exception as exc:
            safe_err = redact_text(str(exc))[:1000]
            persisted = await self._finalize_node_failure_or_cancel(
                run_id=run.id,
                user_id=run.user_id,
                node_id=node_id,
                target_status="failed",
                error_code="NODE_FAILED",
                error_summary=safe_err,
                latency_ms=round((time.monotonic() - node_start) * 1000, 2),
            )
            out_map[code] = NodeOutcome(
                agent_code=code,
                status=persisted,  # type: ignore[arg-type]
                error_code="NODE_FAILED",
                error_summary=safe_err,
            )
            self._emit_dag_event(
                run.id,
                "dag_node_failed",
                {
                    "run_id": str(run.id),
                    "agent_code": code,
                    "tier": self._specs[code].tier,
                    "status": persisted,
                    "error_code": "NODE_FAILED",
                },
            )

    async def _execute_node_with_own_session(
        self,
        *,
        code: str,
        prepared: PreparedDagRun,
        budget: _DagBudgetTracker,
        upstream_outcomes: dict[str, NodeOutcome],
        inherited_degradation: bool,
        inherited_limitations: list[str],
        cloud_sem: asyncio.Semaphore,
        node_start: float,
    ) -> NodeOutcome:
        """C-01: Each node creates & closes its own AsyncSession, ToolRegistry, and ToolFirewall."""
        spec = self._specs[code]
        run = prepared.run
        node_id = prepared.node_ids[code]
        model_calls = 0
        tool_calls = 0
        evidence_codes: list[str] = []

        async with self._session_factory() as node_db:
            tool_reg = self._tool_registry_factory(node_db)
            firewall = ToolFirewall(
                db=node_db,
                registry=tool_reg,
                allowed_tools=spec.allowed_tools,
                evidence_session_factory=self._session_factory,
            )
            ctx = ToolExecutionContext(
                user_id=run.user_id,
                portfolio_id=run.portfolio_id,
                research_run_id=run.id,
            )

            if spec.is_reviewer:
                verdict_out, model_calls = await self._run_independent_reviewer(
                    node_db=node_db,
                    prepared=prepared,
                    budget=budget,
                    upstream_outcomes=upstream_outcomes,
                    cloud_sem=cloud_sem,
                )
                artifact = SpecialistArtifact(
                    agent_code=code,
                    summary=verdict_out.critique_summary,
                    limitations=verdict_out.mandatory_caveats,
                    evidence_refs=[],
                    inherited_degradation=inherited_degradation,
                )
                target_status: Literal["completed", "degraded"] = (
                    "completed"
                    if (verdict_out.verdict == "approved" and not inherited_degradation)
                    else "degraded"
                )
            else:
                artifact, model_calls, tool_calls, evidence_codes = await self._run_specialist_node(
                    node_db=node_db,
                    spec=spec,
                    prepared=prepared,
                    firewall=firewall,
                    ctx=ctx,
                    budget=budget,
                    upstream_outcomes=upstream_outcomes,
                    inherited_degradation=inherited_degradation,
                    inherited_limitations=inherited_limitations,
                    cloud_sem=cloud_sem,
                )
                has_unverified = any(
                    c.validation_status == "unverified" for c in artifact.claims
                )
                target_status = (
                    "degraded"
                    if (inherited_degradation or has_unverified or artifact.ungrounded_prose_detected)
                    else "completed"
                )

        latency_ms = Decimal(str(round((time.monotonic() - node_start) * 1000, 2)))
        out_payload = artifact.model_dump(mode="json")
        out_sha = compute_dag_sha256(out_payload)

        persisted_status = await self._commit_fenced_node_completion(
            run_id=run.id,
            user_id=run.user_id,
            node_id=node_id,
            target_status=target_status,
            output_json=out_payload,
            output_sha256=out_sha,
            evidence_codes=evidence_codes,
            model_calls=model_calls,
            tool_calls=tool_calls,
            latency_ms=latency_ms,
        )
        return NodeOutcome(
            agent_code=code,
            status=persisted_status,  # type: ignore[arg-type]
            artifact=artifact if persisted_status in {"completed", "degraded"} else None,
            model_calls=model_calls,
            tool_calls=tool_calls,
        )

    async def _run_specialist_node(
        self,
        *,
        node_db: AsyncSession,
        spec: SpecialistSpec,
        prepared: PreparedDagRun,
        firewall: ToolFirewall,
        ctx: ToolExecutionContext,
        budget: _DagBudgetTracker,
        upstream_outcomes: dict[str, NodeOutcome],
        inherited_degradation: bool,
        inherited_limitations: list[str],
        cloud_sem: asyncio.Semaphore,
    ) -> tuple[SpecialistArtifact, int, int, list[str]]:
        run = prepared.run
        evidence_codes: list[str] = []
        tool_outputs: list[dict[str, Any]] = []
        tool_calls = 0
        model_calls = 0

        # Tier 1 deterministic tool execution (or primary tool call if portfolio scoped)
        if spec.tier == 1 and spec.allowed_tools and run.portfolio_id is not None:
            primary_tool = sorted(spec.allowed_tools)[0]
            if primary_tool not in {"get_price_history", "dag_market_regime", "get_fx_rate"}:
                if await budget.try_reserve_tool_call(is_critical_slot=True):
                    tool_calls += 1
                    res = await firewall.invoke(ctx=ctx, tool_name=primary_tool, raw_args={})
                    evidence_codes.append(res.evidence_code)
                    tool_outputs.append(
                        {
                            "evidence_code": res.evidence_code,
                            "tool_name": res.tool_name,
                            "output": res.sanitized_payload,
                        }
                    )

        if not spec.uses_llm:
            summary = (
                f"{spec.agent_code} completed deterministic data acquisition ({len(evidence_codes)} evidence item(s))."
            )
            artifact = SpecialistArtifact(
                agent_code=spec.agent_code,
                summary=summary,
                findings=[],
                claims=[],
                limitations=list(dict.fromkeys(inherited_limitations)),
                evidence_refs=evidence_codes,
                inherited_degradation=inherited_degradation,
            )
            return artifact, model_calls, tool_calls, evidence_codes

        # Conditional Tier 2 / Synthesis LLM execution
        if not await budget.try_reserve_model_call(is_reserved_slot=spec.is_synthesis):
            artifact = SpecialistArtifact(
                agent_code=spec.agent_code,
                summary=f"{spec.agent_code} skipped LLM call due to global model budget.",
                limitations=[*inherited_limitations, "Global model-call budget exhausted."],
                evidence_refs=evidence_codes,
                inherited_degradation=True,
            )
            return artifact, model_calls, tool_calls, evidence_codes

        llm_client: LlmClient = self._llm_client_factory(
            db=node_db,
            settings=self._settings,
            keyring=self._keyring,
            user_id=run.user_id,
            provider_code=prepared.provider_code,
            config_id=run.provider_config_id,
            config_name=prepared.config_name,
            endpoint_url=prepared.endpoint_url,
        )

        upstream_blocks = [
            wrap_untrusted_data(
                json.dumps(
                    {
                        "agent_code": up_code,
                        "status": upstream_outcomes[up_code].status,
                        "artifact": upstream_outcomes[up_code].artifact.model_dump(mode="json")
                        if upstream_outcomes[up_code].artifact
                        else None,
                    },
                    separators=(",", ":"),
                    ensure_ascii=False,
                ),
                source=f"specialist:{up_code}",
            )
            for up_code, _req in self._edges[spec.agent_code]
            if up_code in upstream_outcomes
        ]
        skill_blocks: list[str] = []
        if spec.skill_name:
            skill_def = self._skill_registry.get(spec.skill_name)
            if skill_def is not None:
                skill_blocks.append(skill_def.to_untrusted_excerpt())

        sys_prompt = (
            f"You are {spec.agent_code}, a read-only financial analyst. "
            "Never emit trade execution commands. Output ONLY valid JSON matching SpecialistModelOutput."
        )
        req = LlmRequest(
            messages=(
                LlmMessage(role="system", content=sys_prompt),
                LlmMessage(role="user", content=run.query_text),
            ),
            model=prepared.model,
            temperature=0.0,
            max_tokens=2048,
            skill_context=tuple(skill_blocks),
            memory_context=tuple(upstream_blocks),
            tool_outputs=tuple(tool_outputs),
        )
        model_calls += 1
        if prepared.provider_code == "ollama":
            resp = await llm_client.generate(req)
        else:
            async with cloud_sem:
                resp = await llm_client.generate(req)

        raw_obj = resp.parsed_json if isinstance(resp.parsed_json, dict) else json.loads(resp.content_text)
        try:
            model_out = SpecialistModelOutput.model_validate(raw_obj)
        except ValidationError as exc:
            raise LlmResponseValidationError(
                f"Invalid output schema from {spec.agent_code!r}: {exc}"
            ) from exc

        async with self._session_factory() as ev_read_db:
            entries = await EvidenceLedgerService(ev_read_db).list_for_run(
                user_id=run.user_id, research_run_id=run.id
            )

        validated_claims, _unverified = validate_specialist_claims(
            model_out.claims,
            evidence_entries=entries,
            research_run_id=run.id,
            user_id=run.user_id,
        )
        prose_bad, prose_reasons = scan_ungrounded_prose_numbers(
            texts=[model_out.summary, *model_out.findings, *model_out.limitations],
            validated_claims=validated_claims,
            evidence_entries=entries,
        )
        all_limitations = list(
            dict.fromkeys([*inherited_limitations, *model_out.limitations, *prose_reasons])
        )
        artifact = SpecialistArtifact(
            agent_code=spec.agent_code,
            summary=model_out.summary,
            findings=model_out.findings,
            claims=validated_claims,
            limitations=all_limitations,
            evidence_refs=list(dict.fromkeys([*evidence_codes, *model_out.evidence_refs])),
            inherited_degradation=inherited_degradation,
            ungrounded_prose_detected=prose_bad,
            ungrounded_prose_reasons=prose_reasons,
        )
        return artifact, model_calls, tool_calls, evidence_codes

    async def _run_independent_reviewer(
        self,
        *,
        node_db: AsyncSession,
        prepared: PreparedDagRun,
        budget: _DagBudgetTracker,
        upstream_outcomes: dict[str, NodeOutcome],
        cloud_sem: asyncio.Semaphore,
    ) -> tuple[ReviewerVerdictOutput, int]:
        run = prepared.run
        if not await budget.try_reserve_model_call(is_reserved_slot=True):
            raise LlmResponseValidationError("Independent Reviewer could not obtain reserved model call.")

        async with self._session_factory() as ev_read_db:
            entries = await EvidenceLedgerService(ev_read_db).list_for_run(
                user_id=run.user_id, research_run_id=run.id
            )

        synth_art = upstream_outcomes["synthesis_strategist"].artifact
        unverified_claims_count = sum(
            1
            for o in upstream_outcomes.values()
            if o.artifact is not None
            for c in o.artifact.claims
            if c.validation_status == "unverified"
        )
        prose_violations = [
            r
            for o in upstream_outcomes.values()
            if o.artifact is not None
            for r in o.artifact.ungrounded_prose_reasons
        ]

        reviewer_context = {
            "query": run.query_text,
            "synthesis_artifact": synth_art.model_dump(mode="json") if synth_art else None,
            "deterministic_unverified_claims_count": unverified_claims_count,
            "deterministic_prose_violations": prose_violations,
            "evidence_codes": [e.evidence_code for e in entries],
        }
        llm_client = self._llm_client_factory(
            db=node_db,
            settings=self._settings,
            keyring=self._keyring,
            user_id=run.user_id,
            provider_code=prepared.provider_code,
            config_id=run.provider_config_id,
            config_name=prepared.config_name,
            endpoint_url=prepared.endpoint_url,
        )
        req = LlmRequest(
            messages=(
                LlmMessage(
                    role="system",
                    content=(
                        "You are RIAAN's Independent Reviewer. Verify grounding and read-only compliance. "
                        "You cannot promote unverified claims. Respond ONLY with JSON matching ReviewerModelOutput."
                    ),
                ),
                LlmMessage(
                    role="user",
                    content=wrap_untrusted_data(
                        json.dumps(reviewer_context, separators=(",", ":"), ensure_ascii=False),
                        source="reviewer_context",
                    ),
                ),
            ),
            model=prepared.model,
            temperature=0.0,
            max_tokens=1024,
        )
        if prepared.provider_code == "ollama":
            resp = await llm_client.generate(req)
        else:
            async with cloud_sem:
                resp = await llm_client.generate(req)

        raw_obj = resp.parsed_json if isinstance(resp.parsed_json, dict) else json.loads(resp.content_text)
        rev_in = ReviewerModelOutput.model_validate(raw_obj)

        # Deterministic downgrade: LLM verdict cannot override unverified claims or prose violations
        effective_verdict = rev_in.verdict
        caveats = list(rev_in.mandatory_caveats)
        violations = list(dict.fromkeys([*rev_in.policy_violations, *prose_violations]))
        if unverified_claims_count > 0 or prose_violations:
            if effective_verdict == "approved":
                effective_verdict = "rejected_unverified"
            caveats.append("Deterministic citation check detected unverified numeric assertions.")

        verdict_payload = {
            "verdict": effective_verdict,
            "unverified_claims_count": unverified_claims_count,
            "mandatory_caveats": caveats,
            "policy_violations": violations,
            "critique_summary": rev_in.critique_summary,
        }
        verdict_sha = compute_dag_sha256(verdict_payload)

        async with self._session_factory() as v_db:
            parent = (
                await v_db.execute(
                    select(ResearchRun)
                    .where(ResearchRun.id == run.id, ResearchRun.user_id == run.user_id)
                    .with_for_update()
                )
            ).scalar_one()
            if parent.status != "running":
                raise DagInfrastructureError("Parent run is no longer running.")
            v_db.add(
                ReviewerVerdict(
                    research_run_id=run.id,
                    user_id=run.user_id,
                    verdict=effective_verdict,
                    unverified_claims_count=unverified_claims_count,
                    mandatory_caveats_json=caveats,
                    policy_violations_json=violations,
                    critique_summary=redact_text(rev_in.critique_summary)[:4000],
                    verdict_sha256=verdict_sha,
                )
            )
            await v_db.commit()

        self._emit_dag_event(
            run.id,
            "dag_reviewer_verdict",
            {
                "run_id": str(run.id),
                "verdict": effective_verdict,
                "unverified_claims_count": unverified_claims_count,
                "verdict_sha256": verdict_sha,
            },
        )

        return (
            ReviewerVerdictOutput(
                verdict=effective_verdict,
                unverified_claims_count=unverified_claims_count,
                mandatory_caveats=caveats,
                policy_violations=violations,
                critique_summary=rev_in.critique_summary,
                verdict_sha256=verdict_sha,
            ),
            1,
        )

    async def _try_start_node(self, *, run_id: UUID, user_id: UUID, node_id: UUID) -> str:
        """C-29: Parent-first lock order; verify parent.status=='running' before pending->running."""
        now = datetime.now(timezone.utc)
        try:
            async with self._session_factory() as db:
                parent = (
                    await db.execute(
                        select(ResearchRun)
                        .where(ResearchRun.id == run_id, ResearchRun.user_id == user_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if parent is None:
                    raise DagInfrastructureError("Parent ResearchRun missing.")
                node = (
                    await db.execute(
                        select(SpecialistNodeRun)
                        .where(SpecialistNodeRun.id == node_id)
                        .with_for_update()
                    )
                ).scalar_one()
                if parent.status != "running":
                    target = "cancelled" if parent.status == "cancelled" else "skipped"
                    if node.status == "pending":
                        await db.execute(
                            update(SpecialistNodeRun)
                            .where(SpecialistNodeRun.id == node_id, SpecialistNodeRun.status == "pending")
                            .values(
                                status=target,
                                error_code="PARENT_NOT_RUNNING",
                                error_summary=f"Parent run is {parent.status}.",
                                completed_at=now,
                            )
                        )
                        await db.commit()
                        return target
                    await db.commit()
                    return node.status
                res = await db.execute(
                    update(SpecialistNodeRun)
                    .where(SpecialistNodeRun.id == node_id, SpecialistNodeRun.status == "pending")
                    .values(status="running", started_at=now)
                    .returning(SpecialistNodeRun.status)
                )
                updated = res.scalar_one_or_none()
                await db.commit()
                return updated or node.status
        except DagInfrastructureError:
            raise
        except Exception as exc:
            raise DagInfrastructureError(f"Failed starting node {node_id}: {exc}") from exc

    async def _transition_pending_node(
        self,
        *,
        run_id: UUID,
        user_id: UUID,
        node_id: UUID,
        target_status: Literal["skipped", "cancelled"],
        error_code: str,
        error_summary: str,
    ) -> str:
        now = datetime.now(timezone.utc)
        try:
            async with self._session_factory() as db:
                await db.execute(
                    select(ResearchRun.id)
                    .where(ResearchRun.id == run_id, ResearchRun.user_id == user_id)
                    .with_for_update()
                )
                res = await db.execute(
                    update(SpecialistNodeRun)
                    .where(SpecialistNodeRun.id == node_id, SpecialistNodeRun.status == "pending")
                    .values(
                        status=target_status,
                        error_code=error_code,
                        error_summary=redact_text(error_summary)[:2000],
                        completed_at=now,
                    )
                    .returning(SpecialistNodeRun.status)
                )
                updated = res.scalar_one_or_none()
                if updated is None:
                    cur = (
                        await db.execute(
                            select(SpecialistNodeRun.status).where(SpecialistNodeRun.id == node_id)
                        )
                    ).scalar_one()
                    await db.commit()
                    return cur
                await db.commit()
                return updated
        except Exception as exc:
            raise DagInfrastructureError(f"Failed transitioning node {node_id}: {exc}") from exc

    async def _commit_fenced_node_completion(
        self,
        *,
        run_id: UUID,
        user_id: UUID,
        node_id: UUID,
        target_status: Literal["completed", "degraded"],
        output_json: dict[str, Any],
        output_sha256: str,
        evidence_codes: list[str],
        model_calls: int,
        tool_calls: int,
        latency_ms: Decimal,
    ) -> str:
        """C-21 & C-25: Parent-first lock; refuse completion commit if parent != 'running'."""
        now = datetime.now(timezone.utc)
        try:
            async with self._session_factory() as db:
                parent = (
                    await db.execute(
                        select(ResearchRun)
                        .where(ResearchRun.id == run_id, ResearchRun.user_id == user_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                node = (
                    await db.execute(
                        select(SpecialistNodeRun)
                        .where(SpecialistNodeRun.id == node_id)
                        .with_for_update()
                    )
                ).scalar_one()
                if parent is None or parent.status != "running":
                    if node.status == "running":
                        lose_status = (
                            "cancelled"
                            if (parent is not None and parent.status == "cancelled")
                            else "failed"
                        )
                        lose_code = (
                            "RUN_CANCELLED"
                            if lose_status == "cancelled"
                            else "PARENT_NOT_RUNNING"
                        )
                        res_lose = await db.execute(
                            update(SpecialistNodeRun)
                            .where(
                                SpecialistNodeRun.id == node_id,
                                SpecialistNodeRun.status == "running",
                            )
                            .values(
                                status=lose_status,
                                error_code=lose_code,
                                error_summary="Parent run is no longer running.",
                                completed_at=now,
                            )
                            .returning(SpecialistNodeRun.status)
                        )
                        lost_st = res_lose.scalar_one_or_none()
                        await db.commit()
                        return lost_st or node.status
                    await db.rollback()
                    return node.status

                res = await db.execute(
                    update(SpecialistNodeRun)
                    .where(SpecialistNodeRun.id == node_id, SpecialistNodeRun.status == "running")
                    .values(
                        status=target_status,
                        output_json=redact_data(output_json),
                        output_sha256=output_sha256,
                        evidence_codes_json=evidence_codes,
                        model_calls=model_calls,
                        tool_calls=tool_calls,
                        latency_ms=latency_ms,
                        completed_at=now,
                    )
                    .returning(SpecialistNodeRun.status)
                )
                updated = res.scalar_one_or_none()
                await db.commit()
                return updated or node.status
        except Exception as exc:
            raise DagInfrastructureError(f"Failed committing node {node_id}: {exc}") from exc

    async def _finalize_node_failure_or_cancel(
        self,
        *,
        run_id: UUID,
        user_id: UUID,
        node_id: UUID,
        target_status: Literal["failed", "cancelled"],
        error_code: str,
        error_summary: str,
        latency_ms: float,
    ) -> str:
        """C-24 & C-29: Parent-first lock; persist node failure/cancellation; never swallow DB errors."""
        now = datetime.now(timezone.utc)
        try:
            async with self._session_factory() as db:
                parent = (
                    await db.execute(
                        select(ResearchRun)
                        .where(ResearchRun.id == run_id, ResearchRun.user_id == user_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                node = (
                    await db.execute(
                        select(SpecialistNodeRun)
                        .where(SpecialistNodeRun.id == node_id)
                        .with_for_update()
                    )
                ).scalar_one()

                if target_status == "cancelled":
                    allowed_parent = parent is not None and parent.status in {"running", "cancelled"}
                    allowed_node_states = ("pending", "running")
                else:
                    allowed_parent = parent is not None and parent.status == "running"
                    allowed_node_states = ("running",)

                if not allowed_parent or node.status not in allowed_node_states:
                    await db.rollback()
                    return node.status

                res = await db.execute(
                    update(SpecialistNodeRun)
                    .where(
                        SpecialistNodeRun.id == node_id,
                        SpecialistNodeRun.status.in_(allowed_node_states),
                    )
                    .values(
                        status=target_status,
                        error_code=error_code,
                        error_summary=redact_text(error_summary)[:2000],
                        latency_ms=Decimal(str(max(0.0, latency_ms))),
                        completed_at=now,
                    )
                    .returning(SpecialistNodeRun.status)
                )
                updated = res.scalar_one_or_none()
                await db.commit()
                return updated or node.status
        except Exception as exc:
            raise DagInfrastructureError(f"Failed persisting node terminal state {node_id}: {exc}") from exc

    async def _is_parent_cancelled(self, *, run_id: UUID, user_id: UUID) -> bool:
        async with self._session_factory() as db:
            st = (
                await db.execute(
                    select(ResearchRun.status).where(
                        ResearchRun.id == run_id, ResearchRun.user_id == user_id
                    )
                )
            ).scalar_one_or_none()
            return st == "cancelled"

    async def _load_persisted_verdict(
        self, *, run_id: UUID, user_id: UUID
    ) -> ReviewerVerdictOutput | None:
        async with self._session_factory() as db:
            row = (
                await db.execute(
                    select(ReviewerVerdict).where(
                        ReviewerVerdict.research_run_id == run_id,
                        ReviewerVerdict.user_id == user_id,
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            return ReviewerVerdictOutput(
                verdict=row.verdict,  # type: ignore[arg-type]
                unverified_claims_count=row.unverified_claims_count,
                mandatory_caveats=list(row.mandatory_caveats_json or []),
                policy_violations=list(row.policy_violations_json or []),
                critique_summary=row.critique_summary,
                verdict_sha256=row.verdict_sha256,
            )

    async def _finalize_dag_parent(
        self,
        *,
        run_id: UUID,
        user_id: UUID,
        cancel_requested: asyncio.Event,
        intended_status: Literal["completed", "degraded", "failed", "cancelled"],
        recommendation_sha256: str | None,
        error_code: str | None,
        error_summary: str | None,
    ) -> tuple[Literal["completed", "degraded", "failed", "cancelled"], datetime | None]:
        """C-33: Single authoritative parent finalizer with FOR UPDATE & terminal protection."""
        now = datetime.now(timezone.utc)
        async with self._session_factory() as db:
            parent = (
                await db.execute(
                    select(ResearchRun)
                    .where(ResearchRun.id == run_id, ResearchRun.user_id == user_id)
                    .with_for_update()
                )
            ).scalar_one()

            if parent.status != "running":
                await db.commit()
                return parent.status, parent.completed_at  # type: ignore[return-value]

            final_status = "cancelled" if cancel_requested.is_set() else intended_status
            final_code = "RUN_CANCELLED" if final_status == "cancelled" else error_code
            final_summary = (
                "DAG research run cancelled."
                if final_status == "cancelled"
                else (redact_text(error_summary)[:1000] if error_summary else None)
            )
            final_sha = recommendation_sha256 if final_status in {"completed", "degraded"} else None

            res = await db.execute(
                update(ResearchRun)
                .where(
                    ResearchRun.id == run_id,
                    ResearchRun.user_id == user_id,
                    ResearchRun.status == "running",
                )
                .values(
                    status=final_status,
                    recommendation_sha256=final_sha,
                    error_code=final_code,
                    error_summary=final_summary,
                    completed_at=now,
                )
                .returning(ResearchRun.completed_at)
            )
            updated_at = res.scalar_one_or_none()
            if updated_at is not None:
                if final_status == "cancelled":
                    await db.execute(
                        update(SpecialistNodeRun)
                        .where(
                            SpecialistNodeRun.research_run_id == run_id,
                            SpecialistNodeRun.status == "pending",
                        )
                        .values(
                            status="cancelled",
                            error_code="RUN_CANCELLED",
                            error_summary="Parent run cancelled.",
                            completed_at=now,
                        )
                    )
                await append_audit_event(
                    db,
                    event_type=f"dag_research_run_{final_status}",
                    actor_type="user",
                    actor_id=user_id,
                    resource_type="research_run",
                    resource_id=str(run_id),
                    action_metadata={
                        "status": final_status,
                        "recommendation_sha256": final_sha,
                        "error_code": final_code,
                    },
                )
            won = updated_at is not None
            verdict_dict: dict[str, Any] | None = None
            if won:
                v_row = (
                    await db.execute(
                        select(ReviewerVerdict).where(
                            ReviewerVerdict.research_run_id == run_id,
                            ReviewerVerdict.user_id == user_id,
                        )
                    )
                ).scalar_one_or_none()
                if v_row is not None:
                    verdict_dict = {
                        "verdict": v_row.verdict,
                        "unverified_claims_count": v_row.unverified_claims_count,
                        "mandatory_caveats": list(v_row.mandatory_caveats_json or []),
                        "policy_violations": list(v_row.policy_violations_json or []),
                        "critique_summary": redact_text(v_row.critique_summary)[:4000],
                        "verdict_sha256": v_row.verdict_sha256,
                        "created_at": v_row.created_at.isoformat(),
                    }
            await db.commit()
            if won:
                self._emit_dag_terminal(
                    run_id,
                    final_status,
                    {
                        "run_id": str(run_id),
                        "execution_mode": "dag",
                        "status": final_status,
                        "stall_triggered": False,
                        "recommendation_sha256": final_sha,
                        "error_code": final_code,
                        "error_summary": final_summary,
                        "completed_at": updated_at.isoformat() if updated_at else None,
                        "verdict": verdict_dict,
                    },
                )
            return final_status, (updated_at or parent.completed_at)  # type: ignore[return-value]

    async def cancel_dag_run(self, *, run_id: UUID, user_id: UUID) -> tuple[str, bool]:
        """Cancel a DAG run under parent-first lock order; preserves already-completed nodes."""
        now = datetime.now(timezone.utc)
        async with self._session_factory() as db:
            parent = (
                await db.execute(
                    select(ResearchRun)
                    .where(ResearchRun.id == run_id, ResearchRun.user_id == user_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if parent is None:
                raise NotFoundError("Research run not found.")
            if parent.status != "running":
                await db.commit()
                return parent.status, False

            res = await db.execute(
                update(ResearchRun)
                .where(
                    ResearchRun.id == run_id,
                    ResearchRun.user_id == user_id,
                    ResearchRun.status == "running",
                )
                .values(
                    status="cancelled",
                    recommendation_sha256=None,
                    error_code="RUN_CANCELLED",
                    error_summary="DAG research run cancelled.",
                    completed_at=now,
                )
                .returning(ResearchRun.completed_at)
            )
            updated_at = res.scalar_one_or_none()
            won = updated_at is not None
            if won:
                await db.execute(
                    update(SpecialistNodeRun)
                    .where(
                        SpecialistNodeRun.research_run_id == run_id,
                        SpecialistNodeRun.status == "pending",
                    )
                    .values(
                        status="cancelled",
                        error_code="RUN_CANCELLED",
                        error_summary="Parent run cancelled.",
                        completed_at=now,
                    )
                )
                await append_audit_event(
                    db,
                    event_type="dag_research_run_cancelled",
                    actor_type="user",
                    actor_id=user_id,
                    resource_type="research_run",
                    resource_id=str(run_id),
                    action_metadata={"status": "cancelled"},
                )
            await db.commit()
            if won:
                active_task: asyncio.Task[Any] | None = None
                cancel_evt: asyncio.Event | None = None
                if self._event_bus is not None:
                    ctrl = self._event_bus.get_run_control(run_id)
                    if ctrl is not None:
                        active_task = ctrl.task
                        cancel_evt = ctrl.cancel_event
                if active_task is None or cancel_evt is None:
                    active = self._active_runs.get(run_id)
                    if active is not None:
                        if active_task is None:
                            active_task = active[0]
                        if cancel_evt is None:
                            cancel_evt = active[1]
                if cancel_evt is not None:
                    cancel_evt.set()
                if active_task is not None and not active_task.done():
                    active_task.cancel()
                self._emit_dag_terminal(
                    run_id,
                    "cancelled",
                    {
                        "run_id": str(run_id),
                        "execution_mode": "dag",
                        "status": "cancelled",
                        "stall_triggered": False,
                        "recommendation_sha256": None,
                        "error_code": "RUN_CANCELLED",
                        "error_summary": "DAG research run cancelled.",
                        "completed_at": updated_at.isoformat() if updated_at else None,
                        "verdict": None,
                    },
                )
            return ("cancelled" if won else parent.status), won

    async def recover_stale_running_dag_runs(self, *, max_age_seconds: float = 300.0) -> int:
        """C-08: Recover stale running DAG runs & orphaned nodes while preserving completed nodes."""
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(seconds=max(0.0, max_age_seconds))
        async with self._session_factory() as db:
            stale_runs = (
                await db.execute(
                    select(ResearchRun)
                    .where(
                        ResearchRun.status == "running",
                        ResearchRun.execution_mode == "dag",
                        ResearchRun.created_at < cutoff,
                    )
                    .with_for_update(skip_locked=True)
                )
            ).scalars().all()
            recovered = 0
            for parent in stale_runs:
                res = await db.execute(
                    update(ResearchRun)
                    .where(
                        ResearchRun.id == parent.id,
                        ResearchRun.status == "running",
                    )
                    .values(
                        status="failed",
                        recommendation_sha256=None,
                        error_code="STALE_RUN_RECOVERED",
                        error_summary="Recovered stale running DAG research run.",
                        completed_at=now,
                    )
                    .returning(ResearchRun.id)
                )
                if res.scalar_one_or_none() is None:
                    continue
                recovered += 1
                # Orphaned running nodes -> failed; pending nodes -> cancelled; terminal nodes untouched
                await db.execute(
                    update(SpecialistNodeRun)
                    .where(
                        SpecialistNodeRun.research_run_id == parent.id,
                        SpecialistNodeRun.status == "running",
                    )
                    .values(
                        status="failed",
                        error_code="STALE_RUN_RECOVERED",
                        error_summary="Recovered stale running node.",
                        completed_at=now,
                    )
                )
                await db.execute(
                    update(SpecialistNodeRun)
                    .where(
                        SpecialistNodeRun.research_run_id == parent.id,
                        SpecialistNodeRun.status == "pending",
                    )
                    .values(
                        status="cancelled",
                        error_code="PARENT_RUN_RECOVERED",
                        error_summary="Parent run recovered as stale.",
                        completed_at=now,
                    )
                )
                await append_audit_event(
                    db,
                    event_type="dag_research_run_stale_recovered",
                    actor_type="system",
                    actor_id=parent.user_id,
                    resource_type="research_run",
                    resource_id=str(parent.id),
                    action_metadata={"error_code": "STALE_RUN_RECOVERED"},
                )
            await db.commit()
            return recovered
