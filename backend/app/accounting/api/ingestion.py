"""Authenticated Stage 1 Data Provider, Broker Connection, and Raw-Body Import APIs."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.schemas.ingestion import (
    BrokerConnectionOutput,
    DataProviderOutput,
    ExternalImportStageOutput,
    OrphanCleanupOutput,
)
from app.accounting.services.ingestion_service import (
    ImportFoundationService,
    ProviderHealthService,
)
from app.accounting.services.vault import EncryptedFileVault
from app.api.deps import (
    AuthenticatedContext,
    get_app_settings,
    get_auth_context,
    get_secret_cipher,
    require_owner,
)
from app.config.settings import Settings
from app.core.crypto import SecretCipher
from app.core.exceptions import RiaanError
from app.core.responses import ApiResponse, ok
from app.db.session import get_db_session

router = APIRouter(tags=["accounting-ingestion"])


class PayloadTooLargeError(RiaanError):
    status_code = status.HTTP_413_CONTENT_TOO_LARGE
    error_code = "PAYLOAD_TOO_LARGE"


@router.get("/data-providers", response_model=ApiResponse[list[DataProviderOutput]])
async def list_data_providers(
    enabled_only: bool = Query(default=False),
    _ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[DataProviderOutput]]:
    rows = await ProviderHealthService(db).list_providers(enabled_only=enabled_only)
    return ok(rows)


@router.get("/data-providers/{code}", response_model=ApiResponse[DataProviderOutput])
async def get_data_provider_health(
    code: str,
    _ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[DataProviderOutput]:
    out = await ProviderHealthService(db).get_provider_health(code=code)
    return ok(out)


@router.get("/broker-connections", response_model=ApiResponse[list[BrokerConnectionOutput]])
async def list_broker_connections(
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    cipher: SecretCipher = Depends(get_secret_cipher),
) -> ApiResponse[list[BrokerConnectionOutput]]:
    rows = await ProviderHealthService(db, cipher=cipher).list_broker_connections(
        user_id=ctx.user.id
    )
    return ok(rows)


@router.post(
    "/portfolios/{portfolio_id}/imports",
    response_model=ApiResponse[ExternalImportStageOutput],
    status_code=status.HTTP_201_CREATED,
)
async def upload_raw_import(
    portfolio_id: UUID,
    request: Request,
    source_type: str = Query(..., min_length=1, max_length=24),
    original_filename: str = Query(..., min_length=1, max_length=255),
    account_id: UUID | None = Query(default=None),
    statement_from: date | None = Query(default=None),
    statement_to: date | None = Query(default=None),
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
    cipher: SecretCipher = Depends(get_secret_cipher),
) -> ApiResponse[ExternalImportStageOutput]:
    """Stream raw binary statement upload into memory (never touching disk/SpooledTemporaryFile)."""
    max_bytes = settings.max_import_bytes
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_len = int(content_length)
        except ValueError:
            declared_len = -1
        if declared_len > max_bytes:
            raise PayloadTooLargeError(
                f"Upload exceeds maximum allowed size ({max_bytes} bytes)."
            )

    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > max_bytes:
            raise PayloadTooLargeError(
                f"Upload exceeds maximum allowed size ({max_bytes} bytes)."
            )
        buf.extend(chunk)

    # Read optional PDF password strictly in memory; never logged or persisted.
    _pdf_password = request.headers.get("x-pdf-password")
    del _pdf_password

    vault = EncryptedFileVault(settings.vault_dir)
    out = await ImportFoundationService(db, cipher=cipher, vault=vault).stage_raw_upload(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        account_id=account_id,
        source_type=source_type,
        original_filename=original_filename,
        mime_type=request.headers.get("content-type"),
        statement_from=statement_from,
        statement_to=statement_to,
        raw_bytes=bytes(buf),
    )
    return ok(out)


@router.get(
    "/portfolios/{portfolio_id}/imports/{import_id}",
    response_model=ApiResponse[ExternalImportStageOutput],
)
async def get_import_detail(
    portfolio_id: UUID,
    import_id: UUID,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
    cipher: SecretCipher = Depends(get_secret_cipher),
) -> ApiResponse[ExternalImportStageOutput]:
    vault = EncryptedFileVault(settings.vault_dir)
    out = await ImportFoundationService(db, cipher=cipher, vault=vault).get_import(
        user_id=ctx.user.id, portfolio_id=portfolio_id, import_id=import_id
    )
    return ok(out)


@router.post("/vault/cleanup-orphans", response_model=ApiResponse[OrphanCleanupOutput])
async def cleanup_orphan_vault_files(
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
    cipher: SecretCipher = Depends(get_secret_cipher),
) -> ApiResponse[OrphanCleanupOutput]:
    vault = EncryptedFileVault(settings.vault_dir)
    removed = await ImportFoundationService(
        db, cipher=cipher, vault=vault
    ).cleanup_orphan_vault_files(user_id=ctx.user.id)
    return ok(OrphanCleanupOutput(removed_files=removed))
