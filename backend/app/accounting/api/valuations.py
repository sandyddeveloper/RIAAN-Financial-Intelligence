"""Authenticated Portfolio Valuation read API endpoints."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.schemas.projections import (
    ComputeValuationRequest,
    PortfolioValuationOutput,
    PreviewValuationRequest,
    ValuationAttributionOutput,
)
from app.accounting.services.query_service import (
    ProjectionQueryService,
    to_valuation_attribution_output,
)
from app.accounting.services.valuation_service import PortfolioValuationService
from app.api.deps import AuthenticatedContext, get_auth_context, require_owner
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


@router.post("/compute", response_model=ApiResponse[ValuationAttributionOutput])
async def compute_valuation(
    portfolio_id: UUID,
    payload: ComputeValuationRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[ValuationAttributionOutput]:
    result = await PortfolioValuationService(db).compute_valuation(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        valuation_date=payload.valuation_date,
        as_of_ts=payload.as_of_ts,
        valuation_mode=payload.valuation_mode,
    )
    return ok(to_valuation_attribution_output(result, persisted=True))


@router.post("/preview", response_model=ApiResponse[ValuationAttributionOutput])
async def preview_valuation(
    portfolio_id: UUID,
    payload: PreviewValuationRequest,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[ValuationAttributionOutput]:
    eff_date = payload.valuation_date or datetime.now(timezone.utc).date()
    result = await PortfolioValuationService(db).preview_holdings_valuation(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        valuation_date=eff_date,
        as_of_ts=payload.as_of_ts,
        valuation_mode=payload.valuation_mode,
    )
    return ok(to_valuation_attribution_output(result, persisted=False))


@router.get("/holdings", response_model=ApiResponse[ValuationAttributionOutput])
async def get_holdings_valuation(
    portfolio_id: UUID,
    valuation_date: date | None = Query(default=None),
    valuation_mode: Literal["daily_snapshot", "live"] = Query(default="live"),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[ValuationAttributionOutput]:
    eff_date = valuation_date or datetime.now(timezone.utc).date()
    result = await PortfolioValuationService(db).preview_holdings_valuation(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        valuation_date=eff_date,
        valuation_mode=valuation_mode,
    )
    return ok(to_valuation_attribution_output(result, persisted=False))
