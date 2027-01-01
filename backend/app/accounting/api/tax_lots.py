"""Authenticated FIFO Tax Lots & Capital Gains API endpoints."""

from __future__ import annotations

from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.schemas.tax_lots import (
    RebuildTaxLotsRequest,
    TaxLotDisposalOutput,
    TaxLotOutput,
    TaxLotRebuildOutput,
    TaxLotRebuildRunOutput,
    TaxLotSummaryOutput,
)
from app.accounting.services.tax_lot_query_service import TaxLotQueryService
from app.accounting.services.tax_lot_service import Sec112AEvidence, TaxLotReplayService
from app.api.deps import AuthenticatedContext, get_auth_context, require_owner
from app.core.responses import ApiResponse, PaginationMeta, ok
from app.db.session import get_db_session

router = APIRouter(prefix="/portfolios/{portfolio_id}/tax-lots", tags=["accounting-tax-lots"])


@router.post("/rebuild", response_model=ApiResponse[TaxLotRebuildOutput])
async def rebuild_tax_lots(
    portfolio_id: UUID,
    payload: RebuildTaxLotsRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[TaxLotRebuildOutput]:
    evidence_map: dict[UUID, Sec112AEvidence] | None = None
    if payload.sec_112a_evidence:
        evidence_map = {
            txn_id: Sec112AEvidence(
                eligible=ev.eligible,
                fmv_2018_01_31_base=ev.fmv_2018_01_31_base,
                provenance_note=ev.provenance_note,
                evidence_source=ev.evidence_source,
            )
            for txn_id, ev in payload.sec_112a_evidence.items()
        }

    res = await TaxLotReplayService(db).rebuild_portfolio_tax_lots(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        tax_rule_version=payload.tax_rule_version,
        trigger_reason=payload.trigger_reason,
        sec_112a_evidence_by_txn=evidence_map,
    )
    return ok(
        TaxLotRebuildOutput(
            rebuild_run_id=res.rebuild_run_id,
            portfolio_id=res.portfolio_id,
            tax_rule_version=res.tax_rule_version,
            jurisdiction=res.jurisdiction,
            lot_count=res.lot_count,
            disposal_count=res.disposal_count,
            open_lot_count=res.open_lot_count,
            computed_at=res.computed_at,
            sec_112a_provenance=res.sec_112a_provenance,
            ca_review_flags=res.ca_review_flags,
            disclaimer=res.disclaimer,
        )
    )


@router.get("", response_model=ApiResponse[list[TaxLotOutput]])
async def list_tax_lots(
    portfolio_id: UUID,
    account_id: UUID | None = Query(default=None),
    instrument_id: UUID | None = Query(default=None),
    include_closed: bool = Query(default=False),
    rebuild_run_id: UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[TaxLotOutput]]:
    rows, total = await TaxLotQueryService(db).list_tax_lots(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        account_id=account_id,
        instrument_id=instrument_id,
        include_closed=include_closed,
        rebuild_run_id=rebuild_run_id,
        limit=limit,
        offset=offset,
    )
    return ok(rows, pagination=PaginationMeta(total=total, limit=limit, offset=offset))


@router.get("/disposals", response_model=ApiResponse[list[TaxLotDisposalOutput]])
async def list_tax_lot_disposals(
    portfolio_id: UUID,
    instrument_id: UUID | None = Query(default=None),
    term_classification: Literal["STCG", "LTCG", "VDA_FLAT", "UNKNOWN"] | None = Query(
        default=None
    ),
    from_date: date | None = Query(default=None),
    to_date: date | None = Query(default=None),
    rebuild_run_id: UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[TaxLotDisposalOutput]]:
    rows, total = await TaxLotQueryService(db).list_disposals(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        term_classification=term_classification,
        from_date=from_date,
        to_date=to_date,
        rebuild_run_id=rebuild_run_id,
        limit=limit,
        offset=offset,
    )
    return ok(rows, pagination=PaginationMeta(total=total, limit=limit, offset=offset))


@router.get("/summary", response_model=ApiResponse[TaxLotSummaryOutput])
async def get_tax_lot_summary(
    portfolio_id: UUID,
    from_date: date | None = Query(default=None),
    to_date: date | None = Query(default=None),
    rebuild_run_id: UUID | None = Query(default=None),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[TaxLotSummaryOutput]:
    summary = await TaxLotQueryService(db).get_summary(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        from_date=from_date,
        to_date=to_date,
        rebuild_run_id=rebuild_run_id,
    )
    return ok(summary)


@router.get("/rebuild-runs", response_model=ApiResponse[list[TaxLotRebuildRunOutput]])
async def list_tax_lot_rebuild_runs(
    portfolio_id: UUID,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[TaxLotRebuildRunOutput]]:
    rows, total = await TaxLotQueryService(db).list_rebuild_runs(
        user_id=ctx.user.id, portfolio_id=portfolio_id, limit=limit, offset=offset
    )
    return ok(rows, pagination=PaginationMeta(total=total, limit=limit, offset=offset))
