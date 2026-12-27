"""User settings endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthenticatedContext, get_auth_context
from app.core.responses import ApiResponse, ok
from app.db.session import get_db_session
from app.services import foundation_service

router = APIRouter(prefix="/settings", tags=["settings"])


class UserSettingsOutput(BaseModel):
    id: UUID
    base_currency: str
    timezone: str
    risk_profile: str
    preferred_local_model: str | None
    preferences: dict[str, Any]
    updated_at: datetime


class UpdateUserSettingsRequest(BaseModel):
    base_currency: str | None = Field(default=None, min_length=3, max_length=3, pattern=r"^[A-Za-z]{3}$")
    timezone: str | None = Field(default=None, min_length=2, max_length=64)
    risk_profile: Literal["conservative", "moderate", "balanced", "growth", "aggressive"] | None = None
    preferred_local_model: str | None = Field(default=None, max_length=120)
    preferences: dict[str, Any] | None = None


@router.get("", response_model=ApiResponse[UserSettingsOutput])
async def get_settings_endpoint(
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session),
) -> ApiResponse[UserSettingsOutput]:
    row = await foundation_service.get_or_create_user_settings(db, user_id=ctx.user.id)
    return ok(
        UserSettingsOutput(
            id=row.id,
            base_currency=row.base_currency,
            timezone=row.timezone,
            risk_profile=row.risk_profile,
            preferred_local_model=row.preferred_local_model,
            preferences=row.preferences,
            updated_at=row.updated_at,
        )
    )


@router.put("", response_model=ApiResponse[UserSettingsOutput])
async def update_settings_endpoint(
    payload: UpdateUserSettingsRequest,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session),
) -> ApiResponse[UserSettingsOutput]:
    row = await foundation_service.update_user_settings(
        db,
        user_id=ctx.user.id,
        base_currency=payload.base_currency,
        timezone_name=payload.timezone,
        risk_profile=payload.risk_profile,
        preferred_local_model=payload.preferred_local_model,
        preferences=payload.preferences,
    )
    return ok(
        UserSettingsOutput(
            id=row.id,
            base_currency=row.base_currency,
            timezone=row.timezone,
            risk_profile=row.risk_profile,
            preferred_local_model=row.preferred_local_model,
            preferences=row.preferences,
            updated_at=row.updated_at,
        )
    )
