"""Authenticated Market Data (prices & FX rates) ingestion and read API endpoints."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.schemas.market_data import (
    FxRateIngestResponse,
    FxRateOutput,
    IngestFxRateRequest,
    IngestPriceRequest,
    PriceHistoryOutput,
    PriceIngestResponse,
)
from app.accounting.services.market_data_service import MarketDataService
from app.accounting.services.query_service import MarketDataQueryService
from app.api.deps import AuthenticatedContext, get_auth_context, require_owner
from app.core.responses import ApiResponse, ok
from app.db.session import get_db_session

router = APIRouter(prefix="/market-data", tags=["accounting-market-data"])


@router.post("/prices", response_model=ApiResponse[PriceIngestResponse])
async def ingest_price(
    payload: IngestPriceRequest,
    _ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[PriceIngestResponse]:
    out, created = await MarketDataService(db).ingest_price(req=payload)
    return ok(PriceIngestResponse(price=out, created=created))


@router.get("/prices/latest", response_model=ApiResponse[PriceHistoryOutput | None])
async def get_latest_price(
    instrument_id: UUID = Query(...),
    is_adjusted: bool = Query(default=False),
    _ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[PriceHistoryOutput | None]:
    out = await MarketDataQueryService(db).get_latest_price(
        instrument_id=instrument_id, is_adjusted=is_adjusted
    )
    return ok(out)


@router.get("/prices", response_model=ApiResponse[list[PriceHistoryOutput]])
async def list_price_history(
    instrument_id: UUID = Query(...),
    is_adjusted: bool = Query(default=False),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    _ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[PriceHistoryOutput]]:
    rows = await MarketDataQueryService(db).list_price_history(
        instrument_id=instrument_id,
        is_adjusted=is_adjusted,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
    )
    return ok(rows)


@router.post("/fx-rates", response_model=ApiResponse[FxRateIngestResponse])
async def ingest_fx_rate(
    payload: IngestFxRateRequest,
    _ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[FxRateIngestResponse]:
    out, created = await MarketDataService(db).ingest_fx_rate(req=payload)
    return ok(FxRateIngestResponse(fx_rate=out, created=created))


@router.get("/fx-rates/latest", response_model=ApiResponse[FxRateOutput | None])
async def get_latest_fx_rate(
    base_currency: str = Query(..., min_length=2, max_length=10),
    quote_currency: str = Query(..., min_length=2, max_length=10),
    _ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[FxRateOutput | None]:
    out = await MarketDataQueryService(db).get_latest_fx_rate(
        base_currency=base_currency, quote_currency=quote_currency
    )
    return ok(out)


@router.get("/fx-rates", response_model=ApiResponse[list[FxRateOutput]])
async def list_fx_rates(
    base_currency: str = Query(..., min_length=2, max_length=10),
    quote_currency: str = Query(..., min_length=2, max_length=10),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    _ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[FxRateOutput]]:
    rows = await MarketDataQueryService(db).list_fx_rates(
        base_currency=base_currency,
        quote_currency=quote_currency,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
    )
    return ok(rows)
