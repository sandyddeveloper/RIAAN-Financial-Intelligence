"""System info and encrypted configuration endpoints."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthenticatedContext, get_app_settings, get_secret_cipher, require_owner
from app.config.settings import Settings
from app.core.crypto import SecretCipher
from app.core.logging import REDACTED
from app.core.responses import ApiResponse, ok
from app.db.session import get_db_session
from app.services import foundation_service

router = APIRouter(prefix="/system", tags=["system"])


class SystemConfigOutput(BaseModel):
    key: str
    value: str
    is_secret: bool
    description: str | None
    updated_at: datetime


class UpsertSystemConfigRequest(BaseModel):
    key: str = Field(min_length=2, max_length=100, pattern=r"^[a-zA-Z0-9_.\-]+$")
    value: str = Field(min_length=1, max_length=4096)
    is_secret: bool = False
    description: str | None = Field(default=None, max_length=255)


@router.get("/info", response_model=ApiResponse[dict])
async def system_info(
    _ctx: AuthenticatedContext = Depends(require_owner),
    settings: Settings = Depends(get_app_settings),
) -> ApiResponse[dict]:
    """Return safe runtime capability metadata (zero secrets)."""
    return ok(
        {
            "app_name": settings.app_name,
            "version": settings.app_version,
            "env": settings.env,
            "autonomy_mode": "recommendation_only",
            "read_only_mode": settings.read_only_mode,
            "redis_enabled": settings.redis_enabled,
            "db_pool_size": settings.db_pool_size,
            "db_max_overflow": settings.db_max_overflow,
            "ai_engine_loaded": False,
        }
    )


@router.get("/config", response_model=ApiResponse[list[SystemConfigOutput]])
async def list_config(
    _ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session),
) -> ApiResponse[list[SystemConfigOutput]]:
    rows = await foundation_service.list_system_config(db)
    return ok(
        [
            SystemConfigOutput(
                key=r.key,
                value=REDACTED if r.is_secret else r.value_text,
                is_secret=r.is_secret,
                description=r.description,
                updated_at=r.updated_at,
            )
            for r in rows
        ]
    )


@router.put("/config", response_model=ApiResponse[SystemConfigOutput])
async def upsert_config(
    payload: UpsertSystemConfigRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session),
    cipher: SecretCipher = Depends(get_secret_cipher),
) -> ApiResponse[SystemConfigOutput]:
    row = await foundation_service.upsert_system_config(
        db,
        cipher,
        actor_id=ctx.user.id,
        key=payload.key,
        value=payload.value,
        is_secret=payload.is_secret,
        description=payload.description,
    )
    return ok(
        SystemConfigOutput(
            key=row.key,
            value=REDACTED if row.is_secret else row.value_text,
            is_secret=row.is_secret,
            description=row.description,
            updated_at=row.updated_at,
        )
    )
