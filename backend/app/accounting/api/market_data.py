"""Authenticated Market Data (prices & FX rates) ingestion and read API endpoints."""

from __future__ import annotations

from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.errors import InvalidFinancialValueError
from app.accounting.schemas.market_data import (
    FxRateIngestResponse,
    FxRateOutput,
    IngestFxRateRequest,
    IngestPriceRequest,
    ParquetCatalogEntryOutput,
    ParquetCleanupOutput,
    ParquetExportOutput,
    ParquetExportRequest,
    ParquetFxRowOutput,
    ParquetPriceRowOutput,
    ParquetVerifySummaryOutput,
    PriceHistoryOutput,
    PriceIngestResponse,
)
from app.accounting.schemas.market_data_providers import (
    CredentialRotationOutput,
    MarketDataProviderHealthOutput,
    RotateProviderCredentialRequest,
    SyncProviderRequest,
    SyncRunOutput,
)
from app.accounting.services.market_data_providers import (
    KeyringSecretCipher,
    MarketDataAdapterRegistry,
    MarketDataProviderManagementService,
    MarketDataSyncService,
    ProviderCircuitOpenError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTransientError,
    SyncRunFailedError,
    sanitize_provider_error_summary,
)
from app.accounting.services.market_data_service import MarketDataService
from app.accounting.services.parquet_export_service import ParquetExportService
from app.accounting.services.query_service import MarketDataQueryService
from app.api.deps import (
    AuthenticatedContext,
    get_app_settings,
    get_auth_context,
    require_owner,
)
from app.config.settings import Settings
from app.core.exceptions import RiaanError
from app.core.responses import ApiResponse, PaginationMeta, ok
from app.db.session import get_db_session, get_session_factory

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


def get_provider_keyring(request: Request) -> KeyringSecretCipher:
    return request.app.state.provider_keyring


def get_adapter_registry(request: Request) -> MarketDataAdapterRegistry:
    return request.app.state.market_data_adapter_registry


def get_market_data_sync_service(
    keyring: KeyringSecretCipher = Depends(get_provider_keyring),
) -> MarketDataSyncService:
    return MarketDataSyncService(get_session_factory(), keyring=keyring)


@router.get("/providers", response_model=ApiResponse[list[MarketDataProviderHealthOutput]])
async def list_market_data_providers(
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[MarketDataProviderHealthOutput]]:
    rows = await MarketDataProviderManagementService(db).list_providers_health(
        user_id=ctx.user.id,
        is_owner=ctx.user.role == "owner",
    )
    return ok(rows)


@router.get(
    "/providers/{provider_code}",
    response_model=ApiResponse[MarketDataProviderHealthOutput],
)
async def get_market_data_provider(
    provider_code: str,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[MarketDataProviderHealthOutput]:
    out = await MarketDataProviderManagementService(db).get_provider_health(
        provider_code=provider_code,
        user_id=ctx.user.id,
        is_owner=ctx.user.role == "owner",
    )
    return ok(out)


@router.put(
    "/providers/{provider_code}/credentials",
    response_model=ApiResponse[CredentialRotationOutput],
)
async def rotate_provider_credential(
    provider_code: str,
    payload: RotateProviderCredentialRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    keyring: KeyringSecretCipher = Depends(get_provider_keyring),
) -> ApiResponse[CredentialRotationOutput]:
    out = await MarketDataProviderManagementService(db).rotate_user_credential(
        provider_code=provider_code,
        user_id=ctx.user.id,
        api_key=payload.api_key,
        keyring=keyring,
    )
    return ok(out)


@router.delete(
    "/providers/{provider_code}/credentials",
    response_model=ApiResponse[dict[str, str]],
)
async def deactivate_provider_credential(
    provider_code: str,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[dict[str, str]]:
    await MarketDataProviderManagementService(db).deactivate_user_credential(
        provider_code=provider_code,
        user_id=ctx.user.id,
    )
    return ok({"provider_code": provider_code.strip().lower(), "status": "deactivated"})


@router.post(
    "/providers/{provider_code}/sync",
    response_model=ApiResponse[SyncRunOutput],
)
async def sync_provider_market_data(
    provider_code: str,
    payload: SyncProviderRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", min_length=1, max_length=128),
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    registry: MarketDataAdapterRegistry = Depends(get_adapter_registry),
    sync_svc: MarketDataSyncService = Depends(get_market_data_sync_service),
) -> ApiResponse[SyncRunOutput]:
    # Verify provider exists first (404 if unknown).
    await MarketDataProviderManagementService(db).get_provider_health(
        provider_code=provider_code,
        user_id=ctx.user.id,
        is_owner=True,
    )
    adapter = registry.get(provider_code)
    if adapter is None:
        raise InvalidFinancialValueError(
            f"No adapter is currently registered for provider {provider_code!r}."
        )

    try:
        if payload.run_type == "PRICES":
            res = await sync_svc.sync_prices(
                user_id=ctx.user.id,
                adapter=adapter,
                instrument_ids=payload.instrument_ids,
                preferred_id_types=tuple(payload.preferred_id_types),
                from_date=payload.from_date,
                to_date=payload.to_date,
                idempotency_key=idempotency_key,
                fail_fast=payload.fail_fast,
            )
        else:
            res = await sync_svc.sync_fx_rates(
                user_id=ctx.user.id,
                adapter=adapter,
                fx_pairs=payload.fx_pairs,
                from_date=payload.from_date,
                to_date=payload.to_date,
                idempotency_key=idempotency_key,
                fail_fast=payload.fail_fast,
            )
    except ProviderError as exc:
        run_id = getattr(exc, "sync_run_id", None)
        if isinstance(exc, ProviderRateLimitError):
            http_status = status.HTTP_429_TOO_MANY_REQUESTS
        elif isinstance(exc, ProviderCircuitOpenError):
            http_status = status.HTTP_503_SERVICE_UNAVAILABLE
        elif isinstance(exc, ProviderTransientError):
            http_status = status.HTTP_502_BAD_GATEWAY
        else:
            http_status = status.HTTP_422_UNPROCESSABLE_CONTENT
        safe_msg = sanitize_provider_error_summary(exc) or "Provider sync failed."
        if run_id is not None:
            raise SyncRunFailedError(
                safe_msg,
                sync_run_id=str(run_id),
                failure_category=exc.failure_category,
                status_code=http_status,
            ) from exc
        raise RiaanError(safe_msg, status_code=http_status) from exc
    except RiaanError as exc:
        run_id = getattr(exc, "sync_run_id", None)
        if run_id is not None:
            raise SyncRunFailedError(
                sanitize_provider_error_summary(exc.message) or "Sync failed.",
                sync_run_id=str(run_id),
                failure_category=getattr(exc, "failure_category", exc.error_code),
                status_code=exc.status_code,
            ) from exc
        raise

    return ok(
        SyncRunOutput(
            sync_run_id=res.sync_run_id,
            provider_code=res.provider_code,
            run_type=res.run_type,
            status=res.status,
            requested_count=res.requested_count,
            ingested_count=res.ingested_count,
            skipped_count=res.skipped_count,
            error_count=res.error_count,
            idempotent_replay=res.idempotent_replay,
            failure_category=res.failure_category,
            error_summary=sanitize_provider_error_summary(res.error_summary),
        )
    )


@router.get("/sync-runs", response_model=ApiResponse[list[SyncRunOutput]])
async def list_sync_runs(
    provider_code: str | None = Query(default=None),
    run_status: Literal[
        "QUEUED", "RUNNING", "COMPLETED", "PARTIAL", "FAILED", "CANCELLED"
    ] | None = Query(default=None, alias="status"),
    from_date: date | None = Query(default=None),
    to_date: date | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[SyncRunOutput]]:
    rows, total = await MarketDataProviderManagementService(db).list_sync_runs(
        user_id=ctx.user.id,
        provider_code=provider_code,
        status_filter=run_status,
        from_date=from_date,
        to_date=to_date,
        limit=limit,
        offset=offset,
    )
    return ok(rows, pagination=PaginationMeta(total=total, limit=limit, offset=offset))


@router.get("/sync-runs/{sync_run_id}", response_model=ApiResponse[SyncRunOutput])
async def get_sync_run(
    sync_run_id: UUID,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[SyncRunOutput]:
    out = await MarketDataProviderManagementService(db).get_sync_run(
        user_id=ctx.user.id,
        sync_run_id=sync_run_id,
    )
    return ok(out)


@router.post("/parquet/export", response_model=ApiResponse[ParquetExportOutput])
async def export_parquet_partition(
    payload: ParquetExportRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
) -> ApiResponse[ParquetExportOutput]:
    svc = ParquetExportService(db, settings=settings)
    if payload.dataset_kind == "PRICES":
        assert payload.instrument_id is not None and payload.interval is not None
        out = await svc.export_price_partition(
            user_id=ctx.user.id,
            instrument_id=payload.instrument_id,
            provider_code=payload.provider_code,
            interval=payload.interval,
            is_adjusted=payload.is_adjusted,
            partition_year=payload.partition_year,
        )
    else:
        assert (
            payload.base_currency is not None
            and payload.quote_currency is not None
            and payload.rate_type is not None
        )
        out = await svc.export_fx_partition(
            user_id=ctx.user.id,
            base_currency=payload.base_currency,
            quote_currency=payload.quote_currency,
            provider_code=payload.provider_code,
            rate_type=payload.rate_type,
            partition_year=payload.partition_year,
        )
    return ok(out)


@router.get("/parquet/catalog", response_model=ApiResponse[list[ParquetCatalogEntryOutput]])
async def list_parquet_catalog(
    dataset_kind: Literal["PRICES", "FX_RATES"] | None = Query(default=None),
    instrument_id: UUID | None = Query(default=None),
    base_currency: str | None = Query(default=None, min_length=3, max_length=10),
    quote_currency: str | None = Query(default=None, min_length=3, max_length=10),
    provider_id: UUID | None = Query(default=None),
    is_adjusted: bool | None = Query(default=None),
    partition_year: int | None = Query(default=None, ge=1900, le=2200),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
) -> ApiResponse[list[ParquetCatalogEntryOutput]]:
    rows, total = await ParquetExportService(db, settings=settings).list_catalog(
        dataset_kind=dataset_kind,
        instrument_id=instrument_id,
        base_currency=base_currency,
        quote_currency=quote_currency,
        provider_id=provider_id,
        is_adjusted=is_adjusted,
        partition_year=partition_year,
        limit=limit,
        offset=offset,
    )
    return ok(rows, pagination=PaginationMeta(total=total, limit=limit, offset=offset))


@router.get("/parquet/prices", response_model=ApiResponse[list[ParquetPriceRowOutput]])
async def read_parquet_prices(
    instrument_id: UUID = Query(...),
    provider_id: UUID = Query(...),
    interval: Literal["1D", "1H", "SPOT", "NAV"] = Query(...),
    is_adjusted: bool = Query(...),
    partition_year: int = Query(..., ge=1900, le=2200),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
) -> ApiResponse[list[ParquetPriceRowOutput]]:
    rows, total = await ParquetExportService(db, settings=settings).read_price_partition(
        instrument_id=instrument_id,
        provider_id=provider_id,
        interval=interval,
        is_adjusted=is_adjusted,
        partition_year=partition_year,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
        offset=offset,
    )
    return ok(rows, pagination=PaginationMeta(total=total, limit=limit, offset=offset))


@router.get("/parquet/fx-rates", response_model=ApiResponse[list[ParquetFxRowOutput]])
async def read_parquet_fx_rates(
    base_currency: str = Query(..., min_length=3, max_length=10),
    quote_currency: str = Query(..., min_length=3, max_length=10),
    provider_id: UUID = Query(...),
    rate_type: Literal["REFERENCE_EOD", "SPOT", "MANUAL", "INVERSE_DERIVED"] = Query(...),
    partition_year: int = Query(..., ge=1900, le=2200),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
) -> ApiResponse[list[ParquetFxRowOutput]]:
    rows, total = await ParquetExportService(db, settings=settings).read_fx_partition(
        base_currency=base_currency,
        quote_currency=quote_currency,
        provider_id=provider_id,
        rate_type=rate_type,
        partition_year=partition_year,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
        offset=offset,
    )
    return ok(rows, pagination=PaginationMeta(total=total, limit=limit, offset=offset))


@router.post("/parquet/verify", response_model=ApiResponse[ParquetVerifySummaryOutput])
async def verify_parquet_catalog(
    dataset_kind: Literal["PRICES", "FX_RATES"] | None = Query(default=None),
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
) -> ApiResponse[ParquetVerifySummaryOutput]:
    out = await ParquetExportService(db, settings=settings).verify_catalog_integrity(
        user_id=ctx.user.id, dataset_kind=dataset_kind
    )
    return ok(out)


@router.post("/parquet/cleanup-orphans", response_model=ApiResponse[ParquetCleanupOutput])
async def cleanup_parquet_orphans(
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
) -> ApiResponse[ParquetCleanupOutput]:
    removed = await ParquetExportService(db, settings=settings).cleanup_orphans(
        user_id=ctx.user.id
    )
    return ok(ParquetCleanupOutput(removed_files=removed))
