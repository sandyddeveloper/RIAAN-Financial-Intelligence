"""Authenticated Cash Balance read API endpoints."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.schemas.projections import CashBalanceOutput
from app.accounting.services.query_service import ProjectionQueryService
from app.api.deps import AuthenticatedContext, get_auth_context
from app.core.responses import ApiResponse, ok
from app.db.session import get_db_session

router = APIRouter(prefix="/portfolios/{portfolio_id}/cash-balances", tags=["accounting-cash"])


@router.get("", response_model=ApiResponse[list[CashBalanceOutput]])
async def list_cash_balances(
    portfolio_id: UUID,
    account_id: UUID | None = Query(default=None),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[CashBalanceOutput]]:
    rows = await ProjectionQueryService(db).list_cash_balances(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        account_id=account_id,
        currency=currency,
    )
    return ok(rows)
