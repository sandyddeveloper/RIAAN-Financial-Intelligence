"""Authenticated Position read API endpoints."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.schemas.projections import PositionSnapshotOutput
from app.accounting.services.query_service import ProjectionQueryService
from app.api.deps import AuthenticatedContext, get_auth_context
from app.core.responses import ApiResponse, PaginationMeta, ok
from app.db.session import get_db_session

router = APIRouter(prefix="/portfolios/{portfolio_id}/positions", tags=["accounting-positions"])


@router.get("", response_model=ApiResponse[list[PositionSnapshotOutput]])
async def list_current_positions(
    portfolio_id: UUID,
    account_id: UUID | None = Query(default=None),
    include_zero: bool = Query(default=False),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[PositionSnapshotOutput]]:
    rows = await ProjectionQueryService(db).list_current_positions(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        account_id=account_id,
        include_zero=include_zero,
    )
    return ok(rows)


@router.get("/history", response_model=ApiResponse[list[PositionSnapshotOutput]])
async def list_position_history(
    portfolio_id: UUID,
    account_id: UUID | None = Query(default=None),
    instrument_id: UUID | None = Query(default=None),
    from_date: date | None = Query(default=None),
    to_date: date | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[PositionSnapshotOutput]]:
    rows, total = await ProjectionQueryService(db).list_position_history(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        account_id=account_id,
        instrument_id=instrument_id,
        from_date=from_date,
        to_date=to_date,
        limit=limit,
        offset=offset,
    )
    return ok(rows, pagination=PaginationMeta(total=total, limit=limit, offset=offset))
