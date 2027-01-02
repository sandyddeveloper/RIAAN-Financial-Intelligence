"""Stage B4 Research AI REST & SSE endpoints under /api/v1/research."""

from __future__ import annotations

import asyncio
import json
from typing import AsyncIterator
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher
from app.ai_core.credentials import LlmProviderConfigService, LlmProviderConfigSummary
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
    RotateCloudCredentialRequest,
    UpsertMemoryRequest,
)
from app.api.deps import (
    AuthenticatedContext,
    get_app_settings,
    get_auth_context,
    require_owner,
)
from app.config.settings import Settings
from app.core.exceptions import NotFoundError
from app.core.responses import ApiResponse, PaginationMeta, ok
from app.db.models.ai_core import EvidenceLedgerEntry, ResearchRun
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


def _run_to_output(
    row: ResearchRun,
    *,
    recommendation: dict | None = None,
    evidence_count: int = 0,
) -> ResearchRunOutput:
    return ResearchRunOutput(
        id=row.id,
        user_id=row.user_id,
        portfolio_id=row.portfolio_id,
        provider_config_id=row.provider_config_id,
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
        allowed_tools=payload.allowed_tools,
        skill_names=payload.skill_names,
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

    entries: list[EvidenceLedgerEntry] = await EvidenceLedgerService(db).list_for_run(
        user_id=ctx.user.id, research_run_id=run_id
    )
    return ok(
        ResearchRunDetailOutput(
            id=row.id,
            user_id=row.user_id,
            portfolio_id=row.portfolio_id,
            provider_config_id=row.provider_config_id,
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


@router.get("/runs/{run_id}/stream")
async def stream_research_run(
    run_id: UUID,
    request: Request,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
    keyring: KeyringSecretCipher = Depends(_get_provider_keyring),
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

    if row.status != "running":
        terminal_payload = {
            "run_id": str(row.id),
            "status": row.status,
            "stall_triggered": row.stall_triggered,
            "recommendation_sha256": row.recommendation_sha256,
            "error_code": row.error_code,
        }
        terminal_event_name = row.status

        async def _already_terminal_gen() -> AsyncIterator[str]:
            if await request.is_disconnected():
                return
            yield _format_sse(terminal_event_name, terminal_payload)

        return StreamingResponse(_already_terminal_gen(), media_type="text/event-stream")

    channel = event_bus.get_or_create_channel(run_id)
    orchestrator = ResearchOrchestrator(
        session_factory=get_session_factory(),
        settings=settings,
        keyring=keyring,
        event_bus=event_bus,
    )

    async def _live_gen() -> AsyncIterator[str]:
        stop_monitor = asyncio.Event()

        async def _disconnect_monitor() -> None:
            while not stop_monitor.is_set():
                if await request.is_disconnected():
                    await orchestrator.cancel_run(run_id=run_id, user_id=ctx.user.id)
                    return
                await asyncio.sleep(0.1)

        monitor_task = asyncio.create_task(_disconnect_monitor())
        try:
            async for evt in channel.iter_events(is_disconnected=request.is_disconnected):
                if await request.is_disconnected():
                    await orchestrator.cancel_run(run_id=run_id, user_id=ctx.user.id)
                    return
                yield _format_sse(str(evt.get("event") or "message"), dict(evt.get("data") or {}))
        finally:
            stop_monitor.set()
            monitor_task.cancel()
            await asyncio.gather(monitor_task, return_exceptions=True)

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
    settings: Settings = Depends(get_app_settings),
    keyring: KeyringSecretCipher = Depends(_get_provider_keyring),
    event_bus: ResearchEventBus = Depends(_get_event_bus),
) -> ApiResponse[CancelResearchRunOutput]:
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
