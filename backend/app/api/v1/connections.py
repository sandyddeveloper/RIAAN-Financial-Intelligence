"""Read-only broker connection metadata endpoints (never stores/exposes plaintext credentials)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthenticatedContext, get_auth_context, get_secret_cipher, require_owner
from app.core.crypto import SecretCipher
from app.core.responses import ApiResponse, ok
from app.db.session import get_db_session
from app.services import foundation_service

router = APIRouter(prefix="/connections", tags=["connections"])


class CreateConnectionRequest(BaseModel):
    broker_code: str = Field(min_length=2, max_length=40)
    label: str = Field(min_length=1, max_length=80)
    capabilities: list[str] = Field(default_factory=lambda: ["holdings.read"])
    secret_ref: str | None = Field(
        default=None,
        max_length=255,
        description="Pointer/slot name in OS keyring (encrypted at rest; never pass raw trading secrets).",
    )
    metadata: dict[str, Any] = Field(default_factory=dict)


class BrokerConnectionOutput(BaseModel):
    id: UUID
    broker_code: str
    label: str
    access_mode: str
    capabilities: list[str]
    has_secret_ref: bool
    status: str
    last_synced_at: datetime | None
    metadata: dict[str, Any]
    created_at: datetime


@router.get("", response_model=ApiResponse[list[BrokerConnectionOutput]])
async def list_connections(
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session),
) -> ApiResponse[list[BrokerConnectionOutput]]:
    rows = await foundation_service.list_broker_connections(db, user_id=ctx.user.id)
    return ok(
        [
            BrokerConnectionOutput(
                id=row.id,
                broker_code=row.broker_code,
                label=row.label,
                access_mode=row.access_mode,
                capabilities=row.capabilities,
                has_secret_ref=row.secret_ref_encrypted is not None,
                status=row.status,
                last_synced_at=row.last_synced_at,
                metadata=row.metadata_json,
                created_at=row.created_at,
            )
            for row in rows
        ]
    )


@router.post("", response_model=ApiResponse[BrokerConnectionOutput], status_code=status.HTTP_201_CREATED)
async def create_connection(
    payload: CreateConnectionRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session),
    cipher: SecretCipher = Depends(get_secret_cipher),
) -> ApiResponse[BrokerConnectionOutput]:
    row = await foundation_service.create_broker_connection(
        db,
        cipher,
        user_id=ctx.user.id,
        broker_code=payload.broker_code,
        label=payload.label,
        capabilities=payload.capabilities,
        secret_ref=payload.secret_ref,
        metadata_json=payload.metadata,
    )
    return ok(
        BrokerConnectionOutput(
            id=row.id,
            broker_code=row.broker_code,
            label=row.label,
            access_mode=row.access_mode,
            capabilities=row.capabilities,
            has_secret_ref=row.secret_ref_encrypted is not None,
            status=row.status,
            last_synced_at=row.last_synced_at,
            metadata=row.metadata_json,
            created_at=row.created_at,
        )
    )


@router.delete("/{connection_id}", response_model=ApiResponse[dict])
async def delete_connection(
    connection_id: UUID,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session),
) -> ApiResponse[dict]:
    await foundation_service.delete_broker_connection(db, user_id=ctx.user.id, connection_id=connection_id)
    return ok({"deleted": True, "id": str(connection_id)})
