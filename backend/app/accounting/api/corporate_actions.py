"""Authenticated Corporate Action Event and Per-Account Application API endpoints."""

from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.errors import (
    ConflictError,
    InvalidFinancialValueError,
    StaleCorporateActionPreviewError,
)
from app.accounting.schemas.corporate_actions import (
    AmendCorporateActionRequest,
    ApplyCorporateActionRequest,
    ApproveCorporateActionRequest,
    CorporateActionApplicationOutput,
    CorporateActionOutput,
    CreateCorporateActionRequest,
    PreviewCorporateActionRequest,
    ReverseCorporateActionRequest,
    SupersedeCorporateActionRequest,
)
from app.accounting.services.corporate_action_service import (
    CorporateActionApplicationService,
    CorporateActionEventService,
)
from app.api.deps import AuthenticatedContext, get_auth_context, require_owner
from app.core.exceptions import NotFoundError
from app.core.responses import ApiResponse, PaginationMeta, ok
from app.db.session import get_db_session, get_session_factory

router = APIRouter(tags=["accounting-corporate-actions"])


@router.post(
    "/corporate-actions",
    response_model=ApiResponse[CorporateActionOutput],
    status_code=status.HTTP_201_CREATED,
)
async def create_corporate_action(
    payload: CreateCorporateActionRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[CorporateActionOutput]:
    out = await CorporateActionEventService(db).create_event(user_id=ctx.user.id, req=payload)
    return ok(out)


@router.get("/corporate-actions", response_model=ApiResponse[list[CorporateActionOutput]])
async def list_corporate_actions(
    instrument_id: UUID | None = Query(default=None),
    action_type: str | None = Query(default=None, max_length=24),
    event_status: str | None = Query(default=None, max_length=20),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[CorporateActionOutput]]:
    rows, total = await CorporateActionEventService(db).list_events(
        instrument_id=instrument_id,
        action_type=action_type,
        event_status=event_status,
        limit=limit,
        offset=offset,
    )
    return ok(rows, pagination=PaginationMeta(total=total, limit=limit, offset=offset))


@router.get("/corporate-actions/{corporate_action_id}", response_model=ApiResponse[CorporateActionOutput])
async def get_corporate_action(
    corporate_action_id: UUID,
    _ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[CorporateActionOutput]:
    out = await CorporateActionEventService(db).get_event(corporate_action_id=corporate_action_id)
    return ok(out)


@router.patch("/corporate-actions/{corporate_action_id}", response_model=ApiResponse[CorporateActionOutput])
async def amend_corporate_action(
    corporate_action_id: UUID,
    payload: AmendCorporateActionRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[CorporateActionOutput]:
    out = await CorporateActionEventService(db).amend_event(
        user_id=ctx.user.id, corporate_action_id=corporate_action_id, req=payload
    )
    return ok(out)


@router.post(
    "/corporate-actions/{corporate_action_id}/supersede",
    response_model=ApiResponse[dict[str, CorporateActionOutput]],
    status_code=status.HTTP_201_CREATED,
)
async def supersede_corporate_action(
    corporate_action_id: UUID,
    payload: SupersedeCorporateActionRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[dict[str, CorporateActionOutput]]:
    old_evt, new_evt = await CorporateActionEventService(db).supersede_event(
        user_id=ctx.user.id, corporate_action_id=corporate_action_id, req=payload
    )
    return ok({"superseded": old_evt, "replacement": new_evt})


@router.post(
    "/portfolios/{portfolio_id}/corporate-actions/{corporate_action_id}/preview",
    response_model=ApiResponse[CorporateActionApplicationOutput],
)
async def preview_corporate_action(
    portfolio_id: UUID,
    corporate_action_id: UUID,
    payload: PreviewCorporateActionRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[CorporateActionApplicationOutput]:
    out = await CorporateActionApplicationService(db).preview_application(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        corporate_action_id=corporate_action_id,
        req=payload,
    )
    return ok(out)


@router.get(
    "/portfolios/{portfolio_id}/corporate-actions/applications",
    response_model=ApiResponse[list[CorporateActionApplicationOutput]],
)
async def list_corporate_action_applications(
    portfolio_id: UUID,
    corporate_action_id: UUID | None = Query(default=None),
    application_status: str | None = Query(default=None, max_length=24),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[CorporateActionApplicationOutput]]:
    rows, total = await CorporateActionApplicationService(db).list_applications(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        corporate_action_id=corporate_action_id,
        status=application_status,
        limit=limit,
        offset=offset,
    )
    return ok(rows, pagination=PaginationMeta(total=total, limit=limit, offset=offset))


@router.get(
    "/portfolios/{portfolio_id}/corporate-actions/applications/{application_id}",
    response_model=ApiResponse[CorporateActionApplicationOutput],
)
async def get_corporate_action_application(
    portfolio_id: UUID,
    application_id: UUID,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[CorporateActionApplicationOutput]:
    out = await CorporateActionApplicationService(db).get_application(
        user_id=ctx.user.id, portfolio_id=portfolio_id, application_id=application_id
    )
    return ok(out)


@router.post(
    "/portfolios/{portfolio_id}/corporate-actions/applications/{application_id}/approve",
    response_model=ApiResponse[CorporateActionApplicationOutput],
)
async def approve_corporate_action_application(
    portfolio_id: UUID,
    application_id: UUID,
    payload: ApproveCorporateActionRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[CorporateActionApplicationOutput]:
    out = await CorporateActionApplicationService(db).approve_application(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        application_id=application_id,
        req=payload,
    )
    return ok(out)


@router.post(
    "/portfolios/{portfolio_id}/corporate-actions/applications/{application_id}/apply",
    response_model=ApiResponse[CorporateActionApplicationOutput],
)
async def apply_corporate_action_application(
    portfolio_id: UUID,
    application_id: UUID,
    payload: ApplyCorporateActionRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[CorporateActionApplicationOutput]:
    owner_user_id = ctx.user.id
    try:
        out = await CorporateActionApplicationService(db).apply_application(
            user_id=owner_user_id,
            portfolio_id=portfolio_id,
            application_id=application_id,
            req=payload,
        )
        return ok(out)
    except (
        NotFoundError,
        ConflictError,
        StaleCorporateActionPreviewError,
        InvalidFinancialValueError,
    ):
        await db.rollback()
        raise
    except Exception as exc:
        await db.rollback()
        async with get_session_factory()() as iso_db:
            try:
                await CorporateActionApplicationService(iso_db).mark_application_failed(
                    user_id=owner_user_id,
                    portfolio_id=portfolio_id,
                    application_id=application_id,
                    error_summary=str(exc) or exc.__class__.__name__,
                )
                await iso_db.commit()
            except Exception:
                logging.getLogger(__name__).exception(
                    "Failed to persist FAILED corporate action status in isolated session"
                )
                await iso_db.rollback()
        raise


@router.post(
    "/portfolios/{portfolio_id}/corporate-actions/applications/{application_id}/retry",
    response_model=ApiResponse[CorporateActionApplicationOutput],
)
async def retry_corporate_action_application(
    portfolio_id: UUID,
    application_id: UUID,
    payload: ApplyCorporateActionRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[CorporateActionApplicationOutput]:
    owner_user_id = ctx.user.id
    try:
        out = await CorporateActionApplicationService(db).apply_application(
            user_id=owner_user_id,
            portfolio_id=portfolio_id,
            application_id=application_id,
            req=payload,
        )
        return ok(out)
    except (
        NotFoundError,
        ConflictError,
        StaleCorporateActionPreviewError,
        InvalidFinancialValueError,
    ):
        await db.rollback()
        raise
    except Exception as exc:
        await db.rollback()
        async with get_session_factory()() as iso_db:
            try:
                await CorporateActionApplicationService(iso_db).mark_application_failed(
                    user_id=owner_user_id,
                    portfolio_id=portfolio_id,
                    application_id=application_id,
                    error_summary=str(exc) or exc.__class__.__name__,
                )
                await iso_db.commit()
            except Exception:
                logging.getLogger(__name__).exception(
                    "Failed to persist FAILED corporate action status in isolated session"
                )
                await iso_db.rollback()
        raise


@router.post(
    "/portfolios/{portfolio_id}/corporate-actions/applications/{application_id}/reverse",
    response_model=ApiResponse[CorporateActionApplicationOutput],
)
async def reverse_corporate_action_application(
    portfolio_id: UUID,
    application_id: UUID,
    payload: ReverseCorporateActionRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[CorporateActionApplicationOutput]:
    out = await CorporateActionApplicationService(db).reverse_application(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        application_id=application_id,
        req=payload,
    )
    return ok(out)
