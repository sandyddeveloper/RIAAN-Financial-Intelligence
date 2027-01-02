"""Stage B4 Research AI REST & SSE endpoints under /api/v1/research."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, AsyncIterator
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher
from app.ai_core.credentials import LlmProviderConfigService, LlmProviderConfigSummary
from app.ai_core.dag.executor import DagResearchOrchestrator
from app.ai_core.evidence import EvidenceLedgerService
from app.ai_core.memory import ResearchMemoryOutput, ResearchMemoryService
from app.ai_core.orchestrator import (
    LlmClientFactory,
    ResearchEventBus,
    ResearchOrchestrator,
)
from app.ai_core.schemas import (
    CancelResearchRunOutput,
    CloudLlmProviderCode,
    ConfigureOllamaRequest,
    CreateResearchRunRequest,
    DeactivateCloudCredentialRequest,
    EvidenceEntryOutput,
    LlmProviderConfigOutput,
    MemoryEntryOutput,
    ResearchRunDetailOutput,
    ResearchRunOutput,
    ReviewerVerdictSummaryOutput,
    RotateCloudCredentialRequest,
    SpecialistNodeRunOutput,
    UpsertMemoryRequest,
    sanitize_node_output_json,
)
from app.api.deps import (
    AuthenticatedContext,
    get_app_settings,
    get_auth_context,
    require_owner,
)
from app.config.settings import Settings
from app.core.exceptions import NotFoundError
from app.core.logging import redact_text
from app.core.responses import ApiResponse, PaginationMeta, ok
from app.db.models.ai_core import (
    EvidenceLedgerEntry,
    ResearchRun,
    ReviewerVerdict,
    SpecialistNodeRun,
)
from app.db.session import get_db_session, get_session_factory

router = APIRouter(prefix="/research", tags=["research-ai"])


def _get_provider_keyring(
    request: Request,
    settings: Settings = Depends(get_app_settings),
) -> KeyringSecretCipher:
    existing = getattr(request.app.state, "provider_keyring", None)
    if existing is not None:
        return existing
    from app.main import _build_provider_keyring

    kr = _build_provider_keyring(settings)
    request.app.state.provider_keyring = kr
    return kr


def _get_event_bus(request: Request) -> ResearchEventBus:
    bus = getattr(request.app.state, "research_event_bus", None)
    if bus is None:
        bus = ResearchEventBus()
        request.app.state.research_event_bus = bus
    return bus


def _get_llm_client_factory(request: Request) -> LlmClientFactory | None:
    return getattr(request.app.state, "llm_client_factory", None)


def _config_to_output(s: LlmProviderConfigSummary) -> LlmProviderConfigOutput:
    return LlmProviderConfigOutput(
        id=s.id,
        user_id=s.user_id,
        provider_code=s.provider_code,
        config_name=s.config_name,
        is_local=s.is_local,
        endpoint_url=s.endpoint_url,
        default_model=s.default_model,
        cloud_egress_allowed=s.cloud_egress_allowed,
        has_credential=s.has_credential,
        credential_version=s.credential_version,
        encryption_key_version=s.encryption_key_version,
        key_fingerprint=s.key_fingerprint,
        is_active=s.is_active,
        rotated_at=s.rotated_at,
        deactivated_at=s.deactivated_at,
    )


def _verdict_to_output(v: ReviewerVerdict) -> ReviewerVerdictSummaryOutput:
    return ReviewerVerdictSummaryOutput(
        verdict=v.verdict,  # type: ignore[arg-type]
        unverified_claims_count=v.unverified_claims_count,
        mandatory_caveats=list(v.mandatory_caveats_json or []),
        policy_violations=list(v.policy_violations_json or []),
        critique_summary=redact_text(v.critique_summary)[:4000],
        verdict_sha256=v.verdict_sha256,
        created_at=v.created_at,
    )


def _node_to_output(n: SpecialistNodeRun) -> SpecialistNodeRunOutput:
    sanitized, truncated = sanitize_node_output_json(n.output_json, status=n.status)
    return SpecialistNodeRunOutput(
        id=n.id,
        agent_code=n.agent_code,
        tier=n.tier,
        status=n.status,  # type: ignore[arg-type]
        depends_on=list(n.depends_on_json or []),
        evidence_codes=list(n.evidence_codes_json or []),
        model_calls=n.model_calls,
        tool_calls=n.tool_calls,
        latency_ms=float(n.latency_ms),
        output_sha256=n.output_sha256,
        error_code=n.error_code,
        error_summary=redact_text(n.error_summary)[:2000] if n.error_summary else None,
        started_at=n.started_at,
        completed_at=n.completed_at,
        output_json=sanitized,
        output_truncated=truncated,
    )


def _build_terminal_sse_event(
    row: ResearchRun,
    verdict_row: ReviewerVerdict | None,
    *,
    stream_instance_id: str | None = None,
    seq: int = 1,
    is_snapshot_terminal: bool = True,
) -> dict[str, Any]:
    verdict_payload = (
        _verdict_to_output(verdict_row).model_dump(mode="json")
        if verdict_row is not None
        else None
    )
    return {
        "event": row.status,
        "data": {
            "stream_instance_id": stream_instance_id or str(uuid4()),
            "seq": seq,
            "is_snapshot_terminal": is_snapshot_terminal,
            "run_id": str(row.id),
            "execution_mode": row.execution_mode,
            "status": row.status,
            "stall_triggered": row.stall_triggered,
            "recommendation_sha256": row.recommendation_sha256,
            "error_code": row.error_code,
            "error_summary": redact_text(row.error_summary)[:1000] if row.error_summary else None,
            "completed_at": row.completed_at.isoformat() if row.completed_at else None,
            "verdict": verdict_payload,
        },
    }


async def _load_dag_snapshot_repeatable_read(
    *,
    run_id: UUID,
    user_id: UUID,
) -> tuple[ResearchRun | None, list[SpecialistNodeRun], ReviewerVerdict | None]:
    """Read parent run, specialist nodes, and verdict inside one read-only REPEATABLE READ txn."""
    async with get_session_factory()() as snap_db:
        await snap_db.execute(
            text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        )
        run_row = (
            await snap_db.execute(
                select(ResearchRun).where(
                    ResearchRun.id == run_id,
                    ResearchRun.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        if run_row is None:
            return None, [], None
        nodes = list(
            (
                await snap_db.execute(
                    select(SpecialistNodeRun)
                    .where(
                        SpecialistNodeRun.research_run_id == run_id,
                        SpecialistNodeRun.user_id == user_id,
                    )
                    .order_by(SpecialistNodeRun.tier.asc(), SpecialistNodeRun.agent_code.asc())
                )
            ).scalars().all()
        )
        verdict = (
            await snap_db.execute(
                select(ReviewerVerdict).where(
                    ReviewerVerdict.research_run_id == run_id,
                    ReviewerVerdict.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        return run_row, nodes, verdict


def _run_to_output(
    row: ResearchRun,
    *,
    recommendation: dict | None = None,
    evidence_count: int = 0,
    verdict: ReviewerVerdictSummaryOutput | None = None,
) -> ResearchRunOutput:
    return ResearchRunOutput(
        id=row.id,
        user_id=row.user_id,
        portfolio_id=row.portfolio_id,
        provider_config_id=row.provider_config_id,
        execution_mode=row.execution_mode,  # type: ignore[arg-type]
        llm_provider=row.llm_provider,
        llm_model=row.llm_model,
        cloud_egress_used=row.cloud_egress_used,
        query_sha256=row.query_sha256,
        status=row.status,  # type: ignore[arg-type]
        stall_triggered=row.stall_triggered,
        recommendation_sha256=row.recommendation_sha256,
        error_code=row.error_code,
        error_summary=row.error_summary,
        created_at=row.created_at,
        completed_at=row.completed_at,
        recommendation=recommendation,
        verdict=verdict,
        evidence_count=evidence_count,
    )


def _memory_to_output(m: ResearchMemoryOutput) -> MemoryEntryOutput:
    return MemoryEntryOutput(
        id=m.id,
        user_id=m.user_id,
        portfolio_id=m.portfolio_id,
        source_run_id=m.source_run_id,
        memory_key=m.memory_key,
        content_text=m.content_text,
        content_sha256=m.content_sha256,
        tags=list(m.tags),
        created_at=m.created_at,
        updated_at=m.updated_at,
    )


def _format_sse(event_name: str, data: dict) -> str:
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    return f"event: {event_name}\ndata: {payload}\n\n"


# ---------------------------------------------------------------------------
# Provider Configuration (Owner-only mutations, user-scoped reads)
# ---------------------------------------------------------------------------


@router.get("/providers", response_model=ApiResponse[list[LlmProviderConfigOutput]])
async def list_llm_providers(
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    keyring: KeyringSecretCipher = Depends(_get_provider_keyring),
) -> ApiResponse[list[LlmProviderConfigOutput]]:
    items = await LlmProviderConfigService(db, keyring).list_configs(user_id=ctx.user.id)
    return ok([_config_to_output(s) for s in items])


@router.post("/providers/ollama", response_model=ApiResponse[LlmProviderConfigOutput])
async def configure_ollama_provider(
    payload: ConfigureOllamaRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    keyring: KeyringSecretCipher = Depends(_get_provider_keyring),
) -> ApiResponse[LlmProviderConfigOutput]:
    summary = await LlmProviderConfigService(db, keyring).configure_ollama(
        user_id=ctx.user.id,
        default_model=payload.default_model,
        endpoint_url=payload.endpoint_url,
        config_name=payload.config_name,
    )
    return ok(_config_to_output(summary))


@router.put(
    "/providers/{provider_code}/credential",
    response_model=ApiResponse[LlmProviderConfigOutput],
)
async def rotate_cloud_credential(
    provider_code: CloudLlmProviderCode,
    payload: RotateCloudCredentialRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    keyring: KeyringSecretCipher = Depends(_get_provider_keyring),
) -> ApiResponse[LlmProviderConfigOutput]:
    summary = await LlmProviderConfigService(db, keyring).rotate_cloud_credential(
        user_id=ctx.user.id,
        provider_code=provider_code,
        api_key=payload.api_key,
        default_model=payload.default_model,
        config_name=payload.config_name,
        endpoint_url=payload.endpoint_url,
        cloud_egress_allowed=payload.cloud_egress_allowed,
    )
    return ok(_config_to_output(summary))


@router.delete(
    "/providers/{provider_code}/credential",
    response_model=ApiResponse[LlmProviderConfigOutput],
)
async def deactivate_cloud_credential(
    provider_code: CloudLlmProviderCode,
    payload: DeactivateCloudCredentialRequest | None = None,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    keyring: KeyringSecretCipher = Depends(_get_provider_keyring),
) -> ApiResponse[LlmProviderConfigOutput]:
    config_name = payload.config_name if payload is not None else "default"
    summary = await LlmProviderConfigService(db, keyring).deactivate_cloud_credential(
        user_id=ctx.user.id,
        provider_code=provider_code,
        config_name=config_name,
    )
    return ok(_config_to_output(summary))


# ---------------------------------------------------------------------------
# Research Runs & SSE Streaming
# ---------------------------------------------------------------------------


@router.post("/runs", response_model=ApiResponse[ResearchRunOutput])
async def create_research_run(
    payload: CreateResearchRunRequest,
    response: Response,
    ctx: AuthenticatedContext = Depends(require_owner),
    settings: Settings = Depends(get_app_settings),
    keyring: KeyringSecretCipher = Depends(_get_provider_keyring),
    event_bus: ResearchEventBus = Depends(_get_event_bus),
    llm_factory: LlmClientFactory | None = Depends(_get_llm_client_factory),
) -> ApiResponse[ResearchRunOutput]:
    if payload.execution_mode == "dag":
        dag_orch = DagResearchOrchestrator(
            session_factory=get_session_factory(),
            settings=settings,
            keyring=keyring,
            llm_client_factory=llm_factory,
            event_bus=event_bus,
        )
        prepared_dag = await dag_orch.prepare_dag_run(
            user_id=ctx.user.id,
            query_text=payload.query_text,
            portfolio_id=payload.portfolio_id,
            provider_code=payload.provider_code,
            config_name=payload.config_name,
            model=payload.model,
            node_timeout_seconds=payload.dag_node_timeout_seconds,
            global_timeout_seconds=payload.dag_global_timeout_seconds,
        )
        if payload.async_execution:
            dag_task = asyncio.create_task(dag_orch.execute_prepared_dag(prepared_dag))
            event_bus.register_run_control(
                prepared_dag.run.id, dag_task, prepared_dag.cancel_requested
            )
            response.status_code = status.HTTP_202_ACCEPTED
            return ok(_run_to_output(prepared_dag.run))

        event_bus.register_run_control(
            prepared_dag.run.id, asyncio.current_task(), prepared_dag.cancel_requested
        )
        dag_result = await dag_orch.execute_prepared_dag(prepared_dag)
        refreshed, _nodes, verdict_row = await _load_dag_snapshot_repeatable_read(
            run_id=prepared_dag.run.id,
            user_id=ctx.user.id,
        )
        assert refreshed is not None
        async with get_session_factory()() as ev_db:
            ev_count = (
                await ev_db.execute(
                    select(func.count())
                    .select_from(EvidenceLedgerEntry)
                    .where(
                        EvidenceLedgerEntry.research_run_id == prepared_dag.run.id,
                        EvidenceLedgerEntry.user_id == ctx.user.id,
                    )
                )
            ).scalar_one()
        response.status_code = status.HTTP_201_CREATED
        return ok(
            _run_to_output(
                refreshed,
                recommendation=dag_result.recommendation,
                evidence_count=int(ev_count),
                verdict=_verdict_to_output(verdict_row) if verdict_row is not None else None,
            )
        )

    orchestrator = ResearchOrchestrator(
        session_factory=get_session_factory(),
        settings=settings,
        keyring=keyring,
        event_bus=event_bus,
        llm_client_factory=llm_factory,
    )
    prepared = await orchestrator.prepare_run(
        user_id=ctx.user.id,
        query_text=payload.query_text,
        portfolio_id=payload.portfolio_id,
        provider_code=payload.provider_code,
        config_name=payload.config_name,
        model=payload.model,
        allowed_tools=payload.allowed_tools or [],
        skill_names=payload.skill_names or [],
        include_memory=payload.include_memory,
        max_iterations=payload.max_iterations,
        timeout_seconds=payload.timeout_seconds,
        stall_timeout_seconds=payload.stall_timeout_seconds,
    )

    if payload.async_execution:
        task = asyncio.create_task(orchestrator.execute_prepared_run(prepared))
        event_bus.register_task(prepared.run.id, task)
        response.status_code = status.HTTP_202_ACCEPTED
        return ok(_run_to_output(prepared.run))

    result = await orchestrator.execute_prepared_run(prepared)
    async with get_session_factory()() as db:
        refreshed = (
            await db.execute(
                select(ResearchRun).where(
                    ResearchRun.id == prepared.run.id,
                    ResearchRun.user_id == ctx.user.id,
                )
            )
        ).scalar_one()
    response.status_code = status.HTTP_201_CREATED
    return ok(
        _run_to_output(
            refreshed,
            recommendation=result.recommendation,
            evidence_count=result.evidence_count,
        )
    )


@router.get("/runs", response_model=ApiResponse[list[ResearchRunOutput]])
async def list_research_runs(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[ResearchRunOutput]]:
    total = (
        await db.execute(
            select(func.count())
            .select_from(ResearchRun)
            .where(ResearchRun.user_id == ctx.user.id)
        )
    ).scalar_one()
    rows = (
        await db.execute(
            select(ResearchRun)
            .where(ResearchRun.user_id == ctx.user.id)
            .order_by(ResearchRun.created_at.desc(), ResearchRun.id.desc())
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()
    return ok(
        [_run_to_output(r) for r in rows],
        pagination=PaginationMeta(total=int(total), limit=limit, offset=offset),
    )


@router.get("/runs/{run_id}", response_model=ApiResponse[ResearchRunDetailOutput])
async def get_research_run(
    run_id: UUID,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[ResearchRunDetailOutput]:
    row = (
        await db.execute(
            select(ResearchRun).where(
                ResearchRun.id == run_id,
                ResearchRun.user_id == ctx.user.id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("Research run not found.")

    node_runs_out: list[SpecialistNodeRunOutput] = []
    verdict_out: ReviewerVerdictSummaryOutput | None = None
    if row.execution_mode == "dag":
        snap_row, nodes, verdict_row = await _load_dag_snapshot_repeatable_read(
            run_id=run_id, user_id=ctx.user.id
        )
        if snap_row is not None:
            row = snap_row
        node_runs_out = [_node_to_output(n) for n in nodes]
        verdict_out = _verdict_to_output(verdict_row) if verdict_row is not None else None

    entries: list[EvidenceLedgerEntry] = await EvidenceLedgerService(db).list_for_run(
        user_id=ctx.user.id, research_run_id=run_id
    )
    return ok(
        ResearchRunDetailOutput(
            id=row.id,
            user_id=row.user_id,
            portfolio_id=row.portfolio_id,
            provider_config_id=row.provider_config_id,
            execution_mode=row.execution_mode,  # type: ignore[arg-type]
            llm_provider=row.llm_provider,
            llm_model=row.llm_model,
            cloud_egress_used=row.cloud_egress_used,
            query_sha256=row.query_sha256,
            status=row.status,  # type: ignore[arg-type]
            stall_triggered=row.stall_triggered,
            recommendation_sha256=row.recommendation_sha256,
            error_code=row.error_code,
            error_summary=row.error_summary,
            created_at=row.created_at,
            completed_at=row.completed_at,
            verdict=verdict_out,
            reviewer_verdict=verdict_out,
            node_runs=node_runs_out,
            evidence_count=len(entries),
            evidence_entries=[
                EvidenceEntryOutput(
                    id=e.id,
                    evidence_code=e.evidence_code,
                    tool_name=e.tool_name,
                    source_type=e.source_type,
                    source_ref=e.source_ref,
                    data_sha256=e.data_sha256,
                    as_of_timestamp=e.as_of_timestamp,
                )
                for e in entries
            ],
        )
    )


@router.get("/runs/{run_id}/nodes", response_model=ApiResponse[list[SpecialistNodeRunOutput]])
async def list_research_run_nodes(
    run_id: UUID,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[SpecialistNodeRunOutput]]:
    row = (
        await db.execute(
            select(ResearchRun.id).where(
                ResearchRun.id == run_id,
                ResearchRun.user_id == ctx.user.id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("Research run not found.")

    nodes = (
        await db.execute(
            select(SpecialistNodeRun)
            .where(
                SpecialistNodeRun.research_run_id == run_id,
                SpecialistNodeRun.user_id == ctx.user.id,
            )
            .order_by(SpecialistNodeRun.tier.asc(), SpecialistNodeRun.agent_code.asc())
        )
    ).scalars().all()
    return ok([_node_to_output(n) for n in nodes])


@router.get(
    "/runs/{run_id}/nodes/{agent_code}",
    response_model=ApiResponse[SpecialistNodeRunOutput],
)
async def get_research_run_node(
    run_id: UUID,
    agent_code: str,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[SpecialistNodeRunOutput]:
    node = (
        await db.execute(
            select(SpecialistNodeRun).where(
                SpecialistNodeRun.research_run_id == run_id,
                SpecialistNodeRun.user_id == ctx.user.id,
                SpecialistNodeRun.agent_code == agent_code,
            )
        )
    ).scalar_one_or_none()
    if node is None:
        raise NotFoundError("Specialist node run not found.")
    return ok(_node_to_output(node))


@router.get("/runs/{run_id}/stream")
async def stream_research_run(
    run_id: UUID,
    request: Request,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    event_bus: ResearchEventBus = Depends(_get_event_bus),
) -> StreamingResponse:
    row = (
        await db.execute(
            select(ResearchRun).where(
                ResearchRun.id == run_id,
                ResearchRun.user_id == ctx.user.id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("Research run not found.")

    # C2-22: Terminal reconnect works directly from PostgreSQL without creating a channel.
    if row.status != "running":
        verdict_row: ReviewerVerdict | None = None
        if row.execution_mode == "dag":
            snap_row, _nodes, verdict_row = await _load_dag_snapshot_repeatable_read(
                run_id=run_id, user_id=ctx.user.id
            )
            if snap_row is not None:
                row = snap_row
        terminal_evt = _build_terminal_sse_event(
            row,
            verdict_row,
            stream_instance_id=str(uuid4()),
            seq=1,
            is_snapshot_terminal=True,
        )

        async def _already_terminal_gen() -> AsyncIterator[str]:
            if await request.is_disconnected():
                return
            yield _format_sse(str(terminal_evt["event"]), dict(terminal_evt["data"]))

        return StreamingResponse(
            _already_terminal_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    is_dag = row.execution_mode == "dag"
    channel = event_bus.get_or_create_channel(run_id, stamp_envelope=is_dag)
    # C2-21: Atomically subscribe AND capture snapshot_seq BEFORE opening REPEATABLE READ snapshot.
    sub_id, sub_queue, snapshot_seq = channel.subscribe()

    snapshot_evt: dict[str, Any] | None = None
    terminal_from_snap: dict[str, Any] | None = None
    if is_dag:
        snap_row, snap_nodes, snap_verdict = await _load_dag_snapshot_repeatable_read(
            run_id=run_id, user_id=ctx.user.id
        )
        if snap_row is None:
            channel.unsubscribe(sub_id)
            raise NotFoundError("Research run not found.")
        if snap_row.status != "running":
            channel.unsubscribe(sub_id)
            terminal_from_snap = _build_terminal_sse_event(
                snap_row,
                snap_verdict,
                stream_instance_id=str(uuid4()),
                seq=1,
                is_snapshot_terminal=True,
            )
        else:
            snapshot_evt = {
                "event": "dag_snapshot",
                "data": {
                    "stream_instance_id": channel.stream_instance_id,
                    "snapshot_seq": snapshot_seq,
                    "snapshot_taken_at": datetime.now(timezone.utc).isoformat(),
                    "run_id": str(snap_row.id),
                    "execution_mode": "dag",
                    "run_status": snap_row.status,
                    "nodes": [_node_to_output(n).model_dump(mode="json") for n in snap_nodes],
                    "reviewer_verdict": (
                        _verdict_to_output(snap_verdict).model_dump(mode="json")
                        if snap_verdict is not None
                        else None
                    ),
                },
            }

    if terminal_from_snap is not None:
        async def _snap_terminal_gen() -> AsyncIterator[str]:
            if await request.is_disconnected():
                return
            yield _format_sse(
                str(terminal_from_snap["event"]), dict(terminal_from_snap["data"])
            )

        return StreamingResponse(
            _snap_terminal_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def _reconcile_terminal() -> dict[str, Any] | None:
        rec_row, _rec_nodes, rec_verdict = await _load_dag_snapshot_repeatable_read(
            run_id=run_id, user_id=ctx.user.id
        )
        if rec_row is None or rec_row.status == "running":
            return None
        candidate = _build_terminal_sse_event(
            rec_row,
            rec_verdict if rec_row.execution_mode == "dag" else None,
            stream_instance_id=channel.stream_instance_id,
            seq=0,
            is_snapshot_terminal=True,
        )
        # C2-25: Atomically allocate terminal seq or reuse existing canonical terminal event.
        return channel.get_or_set_terminal(candidate)

    # C2-20: Client disconnect unsubscribes ONLY this subscriber; NEVER cancels the research run.
    async def _live_gen() -> AsyncIterator[str]:
        try:
            if snapshot_evt is not None:
                if await request.is_disconnected():
                    return
                yield _format_sse(str(snapshot_evt["event"]), dict(snapshot_evt["data"]))
            async for evt in channel.iter_events(
                is_disconnected=request.is_disconnected,
                subscriber_id=sub_id,
                queue=sub_queue,
                reconcile_fn=_reconcile_terminal,
                reconcile_interval=2.0,
            ):
                if await request.is_disconnected():
                    return
                yield _format_sse(str(evt.get("event") or "message"), dict(evt.get("data") or {}))
        finally:
            channel.unsubscribe(sub_id)

    return StreamingResponse(
        _live_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/runs/{run_id}/cancel", response_model=ApiResponse[CancelResearchRunOutput])
async def cancel_research_run(
    run_id: UUID,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
    keyring: KeyringSecretCipher = Depends(_get_provider_keyring),
    event_bus: ResearchEventBus = Depends(_get_event_bus),
) -> ApiResponse[CancelResearchRunOutput]:
    existing = (
        await db.execute(
            select(ResearchRun).where(
                ResearchRun.id == run_id,
                ResearchRun.user_id == ctx.user.id,
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        raise NotFoundError("Research run not found.")

    if existing.execution_mode == "dag":
        dag_orch = DagResearchOrchestrator(
            session_factory=get_session_factory(),
            settings=settings,
            keyring=keyring,
            event_bus=event_bus,
        )
        _status, was_cancelled = await dag_orch.cancel_dag_run(
            run_id=run_id, user_id=ctx.user.id
        )
        async with get_session_factory()() as read_db:
            row = (
                await read_db.execute(
                    select(ResearchRun).where(
                        ResearchRun.id == run_id,
                        ResearchRun.user_id == ctx.user.id,
                    )
                )
            ).scalar_one()
        return ok(
            CancelResearchRunOutput(
                id=row.id,
                status=row.status,  # type: ignore[arg-type]
                cancelled=was_cancelled,
                completed_at=row.completed_at,
            )
        )

    orchestrator = ResearchOrchestrator(
        session_factory=get_session_factory(),
        settings=settings,
        keyring=keyring,
        event_bus=event_bus,
    )
    row, was_cancelled = await orchestrator.cancel_run(run_id=run_id, user_id=ctx.user.id)
    return ok(
        CancelResearchRunOutput(
            id=row.id,
            status=row.status,  # type: ignore[arg-type]
            cancelled=was_cancelled,
            completed_at=row.completed_at,
        )
    )


# ---------------------------------------------------------------------------
# Research Memory (Owner-only mutations, user-scoped reads)
# ---------------------------------------------------------------------------


@router.put("/memory", response_model=ApiResponse[MemoryEntryOutput])
async def upsert_research_memory(
    payload: UpsertMemoryRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[MemoryEntryOutput]:
    out = await ResearchMemoryService(db).upsert_memory(
        user_id=ctx.user.id,
        memory_key=payload.memory_key,
        content_text=payload.content_text,
        tags=payload.tags,
        portfolio_id=payload.portfolio_id,
        source_run_id=payload.source_run_id,
    )
    return ok(_memory_to_output(out))


@router.get("/memory", response_model=ApiResponse[list[MemoryEntryOutput]])
async def list_research_memories(
    query: str | None = Query(default=None, max_length=200),
    portfolio_id: UUID | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[MemoryEntryOutput]]:
    items = await ResearchMemoryService(db).search_memories(
        user_id=ctx.user.id,
        query=query,
        portfolio_id=portfolio_id,
        limit=limit,
    )
    return ok([_memory_to_output(m) for m in items])


@router.delete("/memory/{memory_key}", response_model=ApiResponse[dict[str, str]])
async def delete_research_memory(
    memory_key: str,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[dict[str, str]]:
    await ResearchMemoryService(db).delete_memory(
        user_id=ctx.user.id,
        memory_key=memory_key,
    )
    return ok({"deleted": memory_key})
