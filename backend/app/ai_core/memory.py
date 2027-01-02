"""Owner-scoped, PII-guarded persistent ResearchMemoryService (Stage B3)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai_core.errors import PiiMemoryBlockedError
from app.ai_core.llm.egress import verify_no_residual_pii
from app.ai_core.untrusted import wrap_untrusted_data
from app.core.audit import append_audit_event
from app.core.exceptions import NotFoundError
from app.core.logging import redact_text
from app.db.models.accounting import Portfolio
from app.db.models.ai_core import ResearchMemoryEntry, ResearchRun

MAX_MEMORY_CONTENT_CHARS = 8000


def assert_no_pii_or_secrets(*, memory_key: str, content_text: str, tags: list[str]) -> None:
    """Fail closed if memory_key, content_text, or any tag contains Indian PII or secrets."""
    fields: list[tuple[str, str]] = [
        ("memory_key", memory_key),
        ("content_text", content_text),
        *((f"tag[{i}]", t) for i, t in enumerate(tags)),
    ]
    for label, val in fields:
        if "\x00" in val:
            raise PiiMemoryBlockedError(f"NUL byte forbidden in {label}.")
        if redact_text(val) != val:
            raise PiiMemoryBlockedError(
                f"Sensitive PII or secret pattern blocked in {label}."
            )
        try:
            verify_no_residual_pii(val)
        except Exception as exc:
            raise PiiMemoryBlockedError(
                f"Sensitive PII or secret pattern blocked in {label}."
            ) from exc


@dataclass(frozen=True)
class ResearchMemoryOutput:
    id: UUID
    user_id: UUID
    portfolio_id: UUID | None
    source_run_id: UUID | None
    memory_key: str
    content_text: str
    content_sha256: str
    tags: tuple[str, ...]
    created_at: datetime
    updated_at: datetime

    def to_untrusted_prompt_block(self) -> str:
        return wrap_untrusted_data(
            self.content_text,
            source=f"memory:{self.memory_key}",
            extra_attrs={"memory_key": self.memory_key},
        )


def _to_output(row: ResearchMemoryEntry) -> ResearchMemoryOutput:
    return ResearchMemoryOutput(
        id=row.id,
        user_id=row.user_id,
        portfolio_id=row.portfolio_id,
        source_run_id=row.source_run_id,
        memory_key=row.memory_key,
        content_text=row.content_text,
        content_sha256=row.content_sha256,
        tags=tuple(row.tags_json or ()),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class ResearchMemoryService:
    """Owner-scoped research memory with layered PII blocking and zero retrieval caching."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def upsert_memory(
        self,
        *,
        user_id: UUID,
        memory_key: str,
        content_text: str,
        tags: list[str] | None = None,
        portfolio_id: UUID | None = None,
        source_run_id: UUID | None = None,
    ) -> ResearchMemoryOutput:
        norm_key = memory_key.strip()
        norm_content = content_text.strip()
        norm_tags = [t.strip() for t in (tags or []) if t.strip()]

        if not norm_key or len(norm_key) > 120:
            raise PiiMemoryBlockedError("memory_key must be between 1 and 120 characters.")
        if not norm_content or len(norm_content) > MAX_MEMORY_CONTENT_CHARS:
            raise PiiMemoryBlockedError(
                f"content_text must be between 1 and {MAX_MEMORY_CONTENT_CHARS} characters."
            )

        assert_no_pii_or_secrets(
            memory_key=norm_key, content_text=norm_content, tags=norm_tags
        )

        # Validate portfolio and source_run ownership before persistence.
        if portfolio_id is not None:
            port = (
                await self._db.execute(
                    select(Portfolio.id).where(
                        Portfolio.id == portfolio_id,
                        Portfolio.user_id == user_id,
                    )
                )
            ).scalar_one_or_none()
            if port is None:
                raise NotFoundError("Portfolio not found for authenticated user.")

        if source_run_id is not None:
            run = (
                await self._db.execute(
                    select(ResearchRun.id).where(
                        ResearchRun.id == source_run_id,
                        ResearchRun.user_id == user_id,
                    )
                )
            ).scalar_one_or_none()
            if run is None:
                raise NotFoundError("Source ResearchRun not found for authenticated user.")

        content_sha256 = hashlib.sha256(norm_content.encode("utf-8")).hexdigest()

        # Serialize concurrent first-time upserts for the same (user_id, memory_key).
        await self._db.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtext("riaan:research_memory"),
                    func.hashtext(f"{user_id}:{norm_key}"),
                )
            )
        )

        existing = (
            await self._db.execute(
                select(ResearchMemoryEntry)
                .where(
                    ResearchMemoryEntry.user_id == user_id,
                    ResearchMemoryEntry.memory_key == norm_key,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()

        if existing is None:
            row = ResearchMemoryEntry(
                user_id=user_id,
                portfolio_id=portfolio_id,
                source_run_id=source_run_id,
                memory_key=norm_key,
                content_text=norm_content,
                content_sha256=content_sha256,
                tags_json=norm_tags,
            )
            self._db.add(row)
        else:
            existing.portfolio_id = portfolio_id
            existing.source_run_id = source_run_id
            existing.content_text = norm_content
            existing.content_sha256 = content_sha256
            existing.tags_json = norm_tags
            row = existing

        await self._db.flush()
        return _to_output(row)

    async def get_memory(
        self, *, user_id: UUID, memory_key: str
    ) -> ResearchMemoryOutput | None:
        row = (
            await self._db.execute(
                select(ResearchMemoryEntry).where(
                    ResearchMemoryEntry.user_id == user_id,
                    ResearchMemoryEntry.memory_key == memory_key.strip(),
                )
            )
        ).scalar_one_or_none()
        return _to_output(row) if row is not None else None

    async def search_memories(
        self,
        *,
        user_id: UUID,
        query: str | None = None,
        portfolio_id: UUID | None = None,
        limit: int = 20,
    ) -> list[ResearchMemoryOutput]:
        stmt = select(ResearchMemoryEntry).where(ResearchMemoryEntry.user_id == user_id)
        if portfolio_id is not None:
            stmt = stmt.where(ResearchMemoryEntry.portfolio_id == portfolio_id)
        if query and query.strip():
            pattern = f"%{query.strip()}%"
            stmt = stmt.where(
                ResearchMemoryEntry.content_text.ilike(pattern)
                | ResearchMemoryEntry.memory_key.ilike(pattern)
            )
        stmt = stmt.order_by(ResearchMemoryEntry.updated_at.desc()).limit(max(1, min(limit, 100)))
        rows = (await self._db.execute(stmt)).scalars().all()
        return [_to_output(r) for r in rows]

    async def delete_memory(self, *, user_id: UUID, memory_key: str) -> None:
        """Hard-delete owner-scoped memory and record AuditEvent in the same transaction."""
        norm_key = memory_key.strip()
        row = (
            await self._db.execute(
                select(ResearchMemoryEntry)
                .where(
                    ResearchMemoryEntry.user_id == user_id,
                    ResearchMemoryEntry.memory_key == norm_key,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise NotFoundError("Research memory entry not found.")

        mem_id = row.id
        await self._db.delete(row)
        await self._db.flush()

        await append_audit_event(
            self._db,
            event_type="research_memory_deleted",
            actor_type="user",
            actor_id=user_id,
            resource_type="research_memory",
            resource_id=str(mem_id),
            action_metadata={"memory_key": norm_key},
        )
        await self._db.flush()
