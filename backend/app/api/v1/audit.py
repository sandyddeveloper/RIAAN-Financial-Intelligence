"""Audit event listing and hash-chain integrity verification endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthenticatedContext, require_owner
from app.core.audit import verify_audit_chain
from app.core.responses import ApiResponse, PaginationMeta, ok
from app.db.models.audit import AuditEvent
from app.db.session import get_db_session

router = APIRouter(prefix="/audit", tags=["audit"])


class AuditEventOutput(BaseModel):
    id: UUID
    seq: int
    event_type: str
    actor_type: str
    actor_id: UUID | None
    resource_type: str | None
    resource_id: str | None
    action_metadata: dict[str, Any]
    prev_event_hash: str
    event_hash: str
    created_at: datetime


class AuditVerifyOutput(BaseModel):
    valid: bool
    total_events: int
    last_seq: int
    last_event_hash: str | None
    broken_seq: int | None = None
    reason: str | None = None


@router.get("/events", response_model=ApiResponse[list[AuditEventOutput]])
async def list_audit_events(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    event_type: str | None = Query(default=None, max_length=80),
    _ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session),
) -> ApiResponse[list[AuditEventOutput]]:
    count_stmt = select(func.count(AuditEvent.id))
    query_stmt = select(AuditEvent).order_by(AuditEvent.seq.desc()).limit(limit).offset(offset)
    if event_type:
        count_stmt = count_stmt.where(AuditEvent.event_type == event_type)
        query_stmt = query_stmt.where(AuditEvent.event_type == event_type)

    total = (await db.execute(count_stmt)).scalar_one()
    rows = (await db.execute(query_stmt)).scalars().all()
    return ok(
        [
            AuditEventOutput(
                id=r.id,
                seq=r.seq,
                event_type=r.event_type,
                actor_type=r.actor_type,
                actor_id=r.actor_id,
                resource_type=r.resource_type,
                resource_id=r.resource_id,
                action_metadata=r.action_metadata,
                prev_event_hash=r.prev_event_hash,
                event_hash=r.event_hash,
                created_at=r.created_at,
            )
            for r in rows
        ],
        pagination=PaginationMeta(total=total, limit=limit, offset=offset),
    )


@router.get("/verify", response_model=ApiResponse[AuditVerifyOutput])
async def verify_audit(
    _ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session),
) -> ApiResponse[AuditVerifyOutput]:
    result = await verify_audit_chain(db)
    return ok(
        AuditVerifyOutput(
            valid=result.valid,
            total_events=result.total_events,
            last_seq=result.last_seq,
            last_event_hash=result.last_event_hash,
            broken_seq=result.broken_seq,
            reason=result.reason,
        )
    )
