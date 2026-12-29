"""Authenticated Portfolio API endpoints."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.schemas.portfolios import (
    CreatePortfolioRequest,
    PortfolioOutput,
    UpdatePortfolioRequest,
)
from app.accounting.services.container_service import PortfolioService
from app.api.deps import AuthenticatedContext, get_auth_context, require_owner
from app.core.responses import ApiResponse, ok
from app.db.session import get_db_session

router = APIRouter(prefix="/portfolios", tags=["accounting-portfolios"])


@router.post("", response_model=ApiResponse[PortfolioOutput], status_code=status.HTTP_201_CREATED)
async def create_portfolio(
    payload: CreatePortfolioRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[PortfolioOutput]:
    out = await PortfolioService(db).create_portfolio(user_id=ctx.user.id, req=payload)
    return ok(out)


@router.get("", response_model=ApiResponse[list[PortfolioOutput]])
async def list_portfolios(
    active_only: bool = Query(default=True),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[PortfolioOutput]]:
    rows = await PortfolioService(db).list_portfolios(
        user_id=ctx.user.id, active_only=active_only
    )
    return ok(rows)


@router.get("/{portfolio_id}", response_model=ApiResponse[PortfolioOutput])
async def get_portfolio(
    portfolio_id: UUID,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[PortfolioOutput]:
    out = await PortfolioService(db).get_portfolio(
        user_id=ctx.user.id, portfolio_id=portfolio_id
    )
    return ok(out)


@router.patch("/{portfolio_id}", response_model=ApiResponse[PortfolioOutput])
async def update_portfolio(
    portfolio_id: UUID,
    payload: UpdatePortfolioRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[PortfolioOutput]:
    out = await PortfolioService(db).update_portfolio(
        user_id=ctx.user.id, portfolio_id=portfolio_id, req=payload
    )
    return ok(out)
