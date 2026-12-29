"""Authenticated Account and Financial Instrument API endpoints."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.schemas.accounts import (
    AccountOutput,
    CreateAccountRequest,
    InstrumentOutput,
)
from app.accounting.services.container_service import AccountService, InstrumentQueryService
from app.api.deps import (
    AuthenticatedContext,
    get_auth_context,
    get_secret_cipher,
    require_owner,
)
from app.core.crypto import SecretCipher
from app.core.responses import ApiResponse, PaginationMeta, ok
from app.db.session import get_db_session

router = APIRouter(tags=["accounting-accounts-instruments"])


@router.post(
    "/portfolios/{portfolio_id}/accounts",
    response_model=ApiResponse[AccountOutput],
    status_code=status.HTTP_201_CREATED,
)
async def create_account(
    portfolio_id: UUID,
    payload: CreateAccountRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    cipher: SecretCipher = Depends(get_secret_cipher),
) -> ApiResponse[AccountOutput]:
    out = await AccountService(db, cipher=cipher).create_account(
        user_id=ctx.user.id, portfolio_id=portfolio_id, req=payload
    )
    return ok(out)


@router.get(
    "/portfolios/{portfolio_id}/accounts",
    response_model=ApiResponse[list[AccountOutput]],
)
async def list_accounts(
    portfolio_id: UUID,
    active_only: bool = Query(default=True),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[AccountOutput]]:
    rows = await AccountService(db).list_accounts(
        user_id=ctx.user.id, portfolio_id=portfolio_id, active_only=active_only
    )
    return ok(rows)


@router.get(
    "/portfolios/{portfolio_id}/accounts/{account_id}",
    response_model=ApiResponse[AccountOutput],
)
async def get_account(
    portfolio_id: UUID,
    account_id: UUID,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[AccountOutput]:
    out = await AccountService(db).get_account(
        user_id=ctx.user.id, portfolio_id=portfolio_id, account_id=account_id
    )
    return ok(out)


@router.get("/instruments", response_model=ApiResponse[list[InstrumentOutput]])
async def list_instruments(
    search: str | None = Query(default=None, max_length=64),
    exchange_code: str | None = Query(default=None, max_length=20),
    active_only: bool = Query(default=True),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[InstrumentOutput]]:
    rows, total = await InstrumentQueryService(db).list_instruments(
        search=search,
        exchange_code=exchange_code,
        active_only=active_only,
        limit=limit,
        offset=offset,
    )
    return ok(rows, pagination=PaginationMeta(total=total, limit=limit, offset=offset))


@router.get("/instruments/{instrument_id}", response_model=ApiResponse[InstrumentOutput])
async def get_instrument(
    instrument_id: UUID,
    _ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[InstrumentOutput]:
    out = await InstrumentQueryService(db).get_instrument(instrument_id=instrument_id)
    return ok(out)
