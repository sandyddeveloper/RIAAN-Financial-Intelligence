"""5-layer Read-Only Tool Firewall with run-scoped cache & EvidenceLedger recording (Stage B3)."""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai_core.errors import (
    EvidenceValidationError,
    ToolFirewallError,
    ToolForbiddenError,
)
from app.ai_core.evidence import (
    EvidenceLedgerService,
    prepare_sanitized_evidence_payload,
)
from app.ai_core.tools.registry import ToolExecutionContext, ToolRegistry
from app.ai_core.untrusted import wrap_untrusted_data
from app.db.models.ai_core import EvidenceLedgerEntry, ResearchRun

_FORBIDDEN_OVERRIDE_KEYS = frozenset(
    {"user_id", "portfolio_id", "owner_id", "account_owner_id", "research_run_id"}
)


def _assert_no_ownership_override(value: Any) -> None:
    """Reject top-level or nested ownership override keys in LLM tool arguments."""
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str) and k.strip().lower() in _FORBIDDEN_OVERRIDE_KEYS:
                raise ToolForbiddenError(
                    f"Tool arguments cannot specify ownership field {k!r}."
                )
            _assert_no_ownership_override(v)
    elif isinstance(value, list):
        for item in value:
            _assert_no_ownership_override(item)


@dataclass(frozen=True)
class ToolInvocationResult:
    tool_name: str
    evidence_code: str
    data_sha256: str
    cache_hit: bool
    wrapped_output: str
    sanitized_payload: dict[str, Any]


@dataclass(frozen=True)
class _CachedEvidence:
    evidence_code: str
    data_sha256: str
    sanitized_payload: dict[str, Any]
    canonical_json: str


class ToolFirewall:
    """Enforces allowlist, scope, argument validation, run-scoped cache, and EvidenceLedger recording."""

    def __init__(
        self,
        *,
        db: AsyncSession,
        registry: ToolRegistry,
        allowed_tools: frozenset[str],
        evidence_session_factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> None:
        if "*" in allowed_tools:
            raise ToolForbiddenError("Wildcard '*' tool allowlists are forbidden.")
        self._db = db
        self._registry = registry
        self._allowed_tools = allowed_tools
        self._evidence_svc = EvidenceLedgerService(db)
        self._evidence_session_factory = evidence_session_factory
        self._cache: dict[tuple[UUID, UUID, UUID | None, str, str], _CachedEvidence] = {}

    async def invoke(
        self,
        *,
        ctx: ToolExecutionContext,
        tool_name: str,
        raw_args: dict[str, Any] | None = None,
    ) -> ToolInvocationResult:
        # Layer 1 & 2: Registered + explicitly allowlisted
        if tool_name not in self._allowed_tools:
            raise ToolForbiddenError(f"Tool {tool_name!r} is not in the run allowlist.")
        tool = self._registry.get(tool_name)
        if tool is None:
            raise ToolForbiddenError(f"Tool {tool_name!r} is not registered.")
        if tool.read_only is not True:
            raise ToolForbiddenError(f"Tool {tool_name!r} is not read-only.")

        # Layer 3: Pre-validate ResearchRun ownership, scope & strict arguments
        run_exists = (
            await self._db.execute(
                select(ResearchRun.id).where(
                    ResearchRun.id == ctx.research_run_id,
                    ResearchRun.user_id == ctx.user_id,
                )
            )
        ).scalar_one_or_none()
        if run_exists is None:
            raise EvidenceValidationError(
                "ResearchRun not found or does not belong to authenticated user."
            )

        if tool.required_scope == "portfolio" and ctx.portfolio_id is None:
            raise ToolFirewallError(
                f"Tool {tool_name!r} requires portfolio scope (portfolio_id missing)."
            )
        args_dict = dict(raw_args or {})
        _assert_no_ownership_override(args_dict)
        try:
            validated_args = tool.args_schema.model_validate(args_dict)
        except ValidationError as exc:
            raise ToolFirewallError(f"Invalid arguments for tool {tool_name!r}: {exc}") from exc

        args_canonical = json.dumps(
            validated_args.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        args_sha = hashlib.sha256(args_canonical.encode("utf-8")).hexdigest()
        cache_key = (
            ctx.research_run_id,
            ctx.user_id,
            ctx.portfolio_id,
            tool_name,
            args_sha,
        )

        # Layer 4: Run-scoped deterministic cache verified against current DB transaction
        cached = self._cache.get(cache_key)
        if cached is not None:
            if self._evidence_session_factory is not None:
                async with self._evidence_session_factory() as check_db:
                    persisted_sha = (
                        await check_db.execute(
                            select(EvidenceLedgerEntry.data_sha256).where(
                                EvidenceLedgerEntry.research_run_id == ctx.research_run_id,
                                EvidenceLedgerEntry.user_id == ctx.user_id,
                                EvidenceLedgerEntry.evidence_code == cached.evidence_code,
                            )
                        )
                    ).scalar_one_or_none()
            else:
                persisted_sha = (
                    await self._db.execute(
                        select(EvidenceLedgerEntry.data_sha256).where(
                            EvidenceLedgerEntry.research_run_id == ctx.research_run_id,
                            EvidenceLedgerEntry.user_id == ctx.user_id,
                            EvidenceLedgerEntry.evidence_code == cached.evidence_code,
                        )
                    )
                ).scalar_one_or_none()
            if persisted_sha == cached.data_sha256:
                wrapped = wrap_untrusted_data(
                    cached.canonical_json,
                    source=f"tool:{tool_name}",
                    evidence_code=cached.evidence_code,
                )
                return ToolInvocationResult(
                    tool_name=tool_name,
                    evidence_code=cached.evidence_code,
                    data_sha256=cached.data_sha256,
                    cache_hit=True,
                    wrapped_output=wrapped,
                    sanitized_payload=copy.deepcopy(cached.sanitized_payload),
                )
            self._cache.pop(cache_key, None)

        raw_result = await tool.handler(ctx, validated_args)

        # Layer 5: Validate, redact, size-check, canonicalize, hash, persist EvidenceLedger, & wrap
        sanitized, _canonical_json, _sha = prepare_sanitized_evidence_payload(raw_result)
        source_ref = (
            f"portfolio:{ctx.portfolio_id}"
            if tool.required_scope == "portfolio"
            else f"{tool.required_scope}:{tool_name}"
        )
        if self._evidence_session_factory is not None:
            async with self._evidence_session_factory() as ev_db:
                recorded = await EvidenceLedgerService(ev_db).record_evidence(
                    user_id=ctx.user_id,
                    research_run_id=ctx.research_run_id,
                    tool_name=tool_name,
                    source_type=tool.source_type,
                    source_ref=source_ref,
                    raw_payload=sanitized,
                )
                await ev_db.commit()
        else:
            recorded = await self._evidence_svc.record_evidence(
                user_id=ctx.user_id,
                research_run_id=ctx.research_run_id,
                tool_name=tool_name,
                source_type=tool.source_type,
                source_ref=source_ref,
                raw_payload=sanitized,
            )
        self._cache[cache_key] = _CachedEvidence(
            evidence_code=recorded.evidence_code,
            data_sha256=recorded.data_sha256,
            sanitized_payload=copy.deepcopy(sanitized),
            canonical_json=recorded.canonical_json,
        )
        wrapped = wrap_untrusted_data(
            recorded.canonical_json,
            source=f"tool:{tool_name}",
            evidence_code=recorded.evidence_code,
        )
        return ToolInvocationResult(
            tool_name=tool_name,
            evidence_code=recorded.evidence_code,
            data_sha256=recorded.data_sha256,
            cache_hit=False,
            wrapped_output=wrapped,
            sanitized_payload=copy.deepcopy(sanitized),
        )
