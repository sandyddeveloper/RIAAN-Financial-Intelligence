"""Authenticated Reconciliation and Import-History read API endpoints."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.schemas.projections import (
    ExternalImportOutput,
    ReconciliationRecordOutput,
)
from app.accounting.services.query_service import ProjectionQueryService
from app.api.deps import AuthenticatedContext, get_auth_context
from app.core.responses import ApiResponse, PaginationMeta, ok
from app.db.session import get_db_session

router = APIRouter(prefix="/portfolios/{portfolio_id}", tags=["accounting-reconciliation"])


@router.get("/reconciliation", response_model=ApiResponse[list[ReconciliationRecordOutput]])
async def list_reconciliation_records(
    portfolio_id: UUID,
    status: str | None = Query(default=None, max_length=24),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[ReconciliationRecordOutput]]:
    rows, total = await ProjectionQueryService(db).list_reconciliation_records(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        status=status,
        limit=limit,
        offset=offset,
    )
    return ok(rows, pagination=PaginationMeta(total=total, limit=limit, offset=offset))


@router.get("/imports", response_model=ApiResponse[list[ExternalImportOutput]])
async def list_imports(
    portfolio_id: UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[ExternalImportOutput]]:
    rows, total = await ProjectionQueryService(db).list_imports(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        limit=limit,
        offset=offset,
    )
    return ok(rows, pagination=PaginationMeta(total=total, limit=limit, offset=offset))
