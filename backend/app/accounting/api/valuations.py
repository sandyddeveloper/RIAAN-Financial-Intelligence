"""Authenticated Portfolio Valuation read API endpoints."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.schemas.projections import PortfolioValuationOutput
from app.accounting.services.query_service import ProjectionQueryService
from app.api.deps import AuthenticatedContext, get_auth_context
from app.core.responses import ApiResponse, PaginationMeta, ok
from app.db.session import get_db_session

router = APIRouter(prefix="/portfolios/{portfolio_id}/valuations", tags=["accounting-valuations"])


@router.get("", response_model=ApiResponse[list[PortfolioValuationOutput]])
async def list_valuations(
    portfolio_id: UUID,
    limit: int = Query(default=30, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[PortfolioValuationOutput]]:
    rows, total = await ProjectionQueryService(db).list_valuations(
        user_id=ctx.user.id, portfolio_id=portfolio_id, limit=limit, offset=offset
    )
    return ok(rows, pagination=PaginationMeta(total=total, limit=limit, offset=offset))


@router.get("/latest", response_model=ApiResponse[PortfolioValuationOutput | None])
async def get_latest_valuation(
    portfolio_id: UUID,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[PortfolioValuationOutput | None]:
    out = await ProjectionQueryService(db).get_latest_valuation(
        user_id=ctx.user.id, portfolio_id=portfolio_id
    )
    return ok(out)
