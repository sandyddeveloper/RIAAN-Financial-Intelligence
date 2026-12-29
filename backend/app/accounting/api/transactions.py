"""Authenticated Transaction preview, posting, reversal, and history API endpoints."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.schemas.transactions import (
    PostTransactionRequest,
    ReverseTransactionRequest,
    TransactionDetailOutput,
    TransactionOutput,
    TransactionPreviewOutput,
)
from app.accounting.services.commands import PostedTransactionResult, ReverseTransactionCommand
from app.accounting.services.posting_service import PostingService
from app.accounting.services.query_service import (
    TransactionQueryService,
    build_post_command,
)
from app.accounting.services.reversal_service import ReversalService
from app.api.deps import AuthenticatedContext, get_auth_context, require_owner
from app.core.responses import ApiResponse, PaginationMeta, ok
from app.db.session import get_db_session

router = APIRouter(prefix="/portfolios/{portfolio_id}/transactions", tags=["accounting-transactions"])


def _posted_to_detail(
    res: PostedTransactionResult, detail: TransactionDetailOutput
) -> TransactionDetailOutput:
    if not res.idempotent_replay:
        return detail
    return detail.model_copy(update={"idempotent_replay": True})


@router.post("/preview", response_model=ApiResponse[TransactionPreviewOutput])
async def preview_transaction(
    portfolio_id: UUID,
    payload: PostTransactionRequest,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[TransactionPreviewOutput]:
    out = await TransactionQueryService(db).preview_transaction(
        user_id=ctx.user.id, portfolio_id=portfolio_id, req=payload
    )
    return ok(out)


@router.post(
    "",
    response_model=ApiResponse[TransactionDetailOutput],
    status_code=status.HTTP_201_CREATED,
)
async def post_transaction(
    portfolio_id: UUID,
    payload: PostTransactionRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[TransactionDetailOutput]:
    cmd = build_post_command(user_id=ctx.user.id, portfolio_id=portfolio_id, req=payload)
    res = await PostingService(db).post_transaction(cmd, commit=False)
    detail = await TransactionQueryService(db).get_transaction(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        transaction_id=res.transaction_id,
    )
    return ok(_posted_to_detail(res, detail))


@router.get("", response_model=ApiResponse[list[TransactionOutput]])
async def list_transactions(
    portfolio_id: UUID,
    account_id: UUID | None = Query(default=None),
    txn_type: str | None = Query(default=None, max_length=24),
    from_date: date | None = Query(default=None),
    to_date: date | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[TransactionOutput]]:
    rows, total = await TransactionQueryService(db).list_transactions(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        account_id=account_id,
        txn_type=txn_type,
        from_date=from_date,
        to_date=to_date,
        limit=limit,
        offset=offset,
    )
    return ok(rows, pagination=PaginationMeta(total=total, limit=limit, offset=offset))


@router.get("/{transaction_id}", response_model=ApiResponse[TransactionDetailOutput])
async def get_transaction(
    portfolio_id: UUID,
    transaction_id: UUID,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[TransactionDetailOutput]:
    detail = await TransactionQueryService(db).get_transaction(
        user_id=ctx.user.id, portfolio_id=portfolio_id, transaction_id=transaction_id
    )
    return ok(detail)


@router.post(
    "/{transaction_id}/reverse",
    response_model=ApiResponse[TransactionDetailOutput],
    status_code=status.HTTP_201_CREATED,
)
async def reverse_transaction(
    portfolio_id: UUID,
    transaction_id: UUID,
    payload: ReverseTransactionRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[TransactionDetailOutput]:
    res = await ReversalService(db).reverse_transaction(
        ReverseTransactionCommand(
            user_id=ctx.user.id,
            portfolio_id=portfolio_id,
            transaction_id=transaction_id,
            notes=payload.notes,
            idempotency_key=payload.idempotency_key,
            correlation_id=payload.correlation_id,
        ),
        commit=False,
    )
    detail = await TransactionQueryService(db).get_transaction(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        transaction_id=res.transaction_id,
    )
    return ok(_posted_to_detail(res, detail))
