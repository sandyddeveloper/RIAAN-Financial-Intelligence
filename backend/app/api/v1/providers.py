"""Data provider registry endpoints."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthenticatedContext, get_auth_context, require_owner
from app.core.responses import ApiResponse, ok
from app.db.session import get_db_session
from app.services import foundation_service

router = APIRouter(prefix="/providers", tags=["providers"])


class DataProviderOutput(BaseModel):
    id: UUID
    code: str
    name: str
    category: str
    base_url: str | None
    requires_auth: bool
    is_read_only: bool
    is_enabled: bool
    rate_limit_rpm: int
    circuit_state: str
    cooldown_until: datetime | None
    last_success_at: datetime | None
    notes: str | None


class ToggleProviderRequest(BaseModel):
    is_enabled: bool


@router.get("", response_model=ApiResponse[list[DataProviderOutput]])
async def list_providers(
    _ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session),
) -> ApiResponse[list[DataProviderOutput]]:
    rows = await foundation_service.list_data_providers(db)
    return ok(
        [
            DataProviderOutput(
                id=r.id,
                code=r.code,
                name=r.name,
                category=r.category,
                base_url=r.base_url,
                requires_auth=r.requires_auth,
                is_read_only=r.is_read_only,
                is_enabled=r.is_enabled,
                rate_limit_rpm=r.rate_limit_rpm,
                circuit_state=r.circuit_state,
                cooldown_until=r.cooldown_until,
                last_success_at=r.last_success_at,
                notes=r.notes,
            )
            for r in rows
        ]
    )


@router.patch("/{code}", response_model=ApiResponse[DataProviderOutput])
async def toggle_provider(
    code: str,
    payload: ToggleProviderRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session),
) -> ApiResponse[DataProviderOutput]:
    r = await foundation_service.set_provider_enabled(
        db, actor_id=ctx.user.id, code=code, is_enabled=payload.is_enabled
    )
    return ok(
        DataProviderOutput(
            id=r.id,
            code=r.code,
            name=r.name,
            category=r.category,
            base_url=r.base_url,
            requires_auth=r.requires_auth,
            is_read_only=r.is_read_only,
            is_enabled=r.is_enabled,
            rate_limit_rpm=r.rate_limit_rpm,
            circuit_state=r.circuit_state,
            cooldown_until=r.cooldown_until,
            last_success_at=r.last_success_at,
            notes=r.notes,
        )
    )
