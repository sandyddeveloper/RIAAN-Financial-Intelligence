"""Authenticated Stage 1 Data Provider, Broker Connection, and Raw-Body Import APIs."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.errors import InvalidFinancialValueError
from app.accounting.schemas.ingestion import (
    BrokerConnectionOutput,
    CasReconciliationRunOutput,
    CommitImportRequest,
    DataProviderOutput,
    ExternalImportStageOutput,
    ImportRecordOutput,
    OrphanCleanupOutput,
    ReconcileCasImportRequest,
    ReconciliationRunRecordOutput,
    ResolveReconciliationRequest,
    RunReconciliationRequest,
)
from app.accounting.services.import_commit_service import (
    DuplicateDecisionInput,
    ImportCommitService,
)
from app.accounting.services.ingestion_service import (
    ImportFoundationService,
    ProviderHealthService,
)
from app.accounting.services.reconciliation_service import (
    ExternalReconciliationInput,
    ReconciliationOutput,
    ReconciliationService,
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

    # Reject X-PDF-Password on upload; passwords are accepted only on /parse.
    if "x-pdf-password" in request.headers:
        raise InvalidFinancialValueError(
            "X-PDF-Password header is only accepted on the /parse endpoint, not during upload."
        )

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


def _to_recon_api_output(out: ReconciliationOutput) -> ReconciliationRunRecordOutput:
    return ReconciliationRunRecordOutput(
        id=out.id,
        run_id=out.run_id,
        portfolio_id=out.portfolio_id,
        account_id=out.account_id,
        import_id=out.import_id,
        instrument_id=out.instrument_id,
        statement_date=out.statement_date,
        as_of_date=out.as_of_date,
        reconciliation_scope=out.reconciliation_scope,
        source_side=out.source_side,
        tolerance_policy_version=out.tolerance_policy_version,
        external_position_key=out.external_position_key,
        run_key_sha256=out.run_key_sha256,
        is_legacy_backfill=out.is_legacy_backfill,
        ledger_value=str(out.ledger_value) if out.ledger_value is not None else None,
        external_value=str(out.external_value) if out.external_value is not None else None,
        difference=str(out.difference) if out.difference is not None else None,
        tolerance_used=str(out.tolerance_used),
        unit_or_currency=out.unit_or_currency,
        status=out.status,
        resolution_txn_id=out.resolution_txn_id,
        resolution_notes=out.resolution_notes,
        resolved_at=out.resolved_at,
        methodology_difference=out.methodology_difference,
        fx_status=out.fx_status,
        folio_verification_status=out.folio_verification_status,
    )


@router.get(
    "/portfolios/{portfolio_id}/imports",
    response_model=ApiResponse[list[ExternalImportStageOutput]],
)
async def list_portfolio_imports(
    portfolio_id: UUID,
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
    cipher: SecretCipher = Depends(get_secret_cipher),
) -> ApiResponse[list[ExternalImportStageOutput]]:
    vault = EncryptedFileVault(settings.vault_dir)
    rows = await ImportFoundationService(db, cipher=cipher, vault=vault).list_imports(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        status=status_filter,
        limit=limit,
        offset=offset,
    )
    return ok(rows)


@router.get(
    "/portfolios/{portfolio_id}/imports/{import_id}/records",
    response_model=ApiResponse[list[ImportRecordOutput]],
)
async def list_import_records(
    portfolio_id: UUID,
    import_id: UUID,
    status_filter: str | None = Query(default=None, alias="status"),
    record_kind: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
    cipher: SecretCipher = Depends(get_secret_cipher),
) -> ApiResponse[list[ImportRecordOutput]]:
    vault = EncryptedFileVault(settings.vault_dir)
    rows = await ImportFoundationService(db, cipher=cipher, vault=vault).list_import_records(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        import_id=import_id,
        status=status_filter,
        record_kind=record_kind,
        limit=limit,
        offset=offset,
    )
    return ok(rows)


@router.post(
    "/portfolios/{portfolio_id}/imports/{import_id}/parse",
    response_model=ApiResponse[ExternalImportStageOutput],
)
async def parse_staged_import(
    portfolio_id: UUID,
    import_id: UUID,
    request: Request,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
    cipher: SecretCipher = Depends(get_secret_cipher),
) -> ApiResponse[ExternalImportStageOutput]:
    pdf_password = request.headers.get("x-pdf-password")
    vault = EncryptedFileVault(settings.vault_dir)
    try:
        out = await ImportFoundationService(
            db, cipher=cipher, vault=vault
        ).parse_and_normalize_import(
            user_id=ctx.user.id,
            portfolio_id=portfolio_id,
            import_id=import_id,
            pdf_password=pdf_password,
        )
    finally:
        pdf_password = None  # Best-effort reference clearing
    return ok(out)


@router.post(
    "/portfolios/{portfolio_id}/imports/{import_id}/commit",
    response_model=ApiResponse[ExternalImportStageOutput],
)
async def commit_staged_import(
    portfolio_id: UUID,
    import_id: UUID,
    body: CommitImportRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[ExternalImportStageOutput]:
    decisions: dict[UUID, DuplicateDecisionInput] = {}
    for item in body.decisions:
        if item.import_record_id in decisions:
            raise InvalidFinancialValueError(
                f"Duplicate decision provided for import_record_id={item.import_record_id}."
            )
        decisions[item.import_record_id] = DuplicateDecisionInput(
            action=item.action, reason=item.reason
        )
    out = await ImportCommitService(db).commit_import_batch(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        import_id=import_id,
        suspected_decisions=decisions,
    )
    return ok(out)


@router.post(
    "/portfolios/{portfolio_id}/reconciliation/run",
    response_model=ApiResponse[list[ReconciliationRunRecordOutput]],
)
async def run_portfolio_reconciliation(
    portfolio_id: UUID,
    body: RunReconciliationRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[ReconciliationRunRecordOutput]]:
    items = [
        ExternalReconciliationInput(
            reconciliation_scope=it.reconciliation_scope,
            source_side=it.source_side,
            statement_date=it.statement_date,
            external_value=it.external_value,
            account_id=it.account_id,
            import_id=it.import_id,
            instrument_id=it.instrument_id,
            external_position_key=it.external_position_key,
            unit_or_currency=it.unit_or_currency,
            cash_basis=it.cash_basis,
            external_cost_basis_method=it.external_cost_basis_method,
        )
        for it in body.items
    ]
    rows = await ReconciliationService(db).run_reconciliation(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        items=items,
        tolerance_policy_version=body.tolerance_policy_version,
    )
    return ok([_to_recon_api_output(r) for r in rows])


@router.get(
    "/portfolios/{portfolio_id}/reconciliation/records",
    response_model=ApiResponse[list[ReconciliationRunRecordOutput]],
)
async def list_portfolio_reconciliation_records(
    portfolio_id: UUID,
    status_filter: str | None = Query(default=None, alias="status"),
    reconciliation_scope: str | None = Query(default=None),
    run_id: UUID | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[ReconciliationRunRecordOutput]]:
    rows = await ReconciliationService(db).list_records(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        status=status_filter,
        reconciliation_scope=reconciliation_scope,
        run_id=run_id,
        limit=limit,
        offset=offset,
    )
    return ok([_to_recon_api_output(r) for r in rows])


@router.post(
    "/portfolios/{portfolio_id}/reconciliation/records/{record_id}/resolve",
    response_model=ApiResponse[ReconciliationRunRecordOutput],
)
async def resolve_portfolio_reconciliation_record(
    portfolio_id: UUID,
    record_id: UUID,
    body: ResolveReconciliationRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[ReconciliationRunRecordOutput]:
    out = await ReconciliationService(db).resolve_discrepancy(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        record_id=record_id,
        resolution_status=body.resolution_status,
        resolution_notes=body.resolution_notes,
        resolution_txn_id=body.resolution_txn_id,
        adjustment_account_id=body.adjustment_account_id,
        adjustment_amount=body.adjustment_amount,
        adjustment_currency=body.adjustment_currency,
        adjustment_direction=body.adjustment_direction,
    )
    return ok(_to_recon_api_output(out))


@router.post(
    "/portfolios/{portfolio_id}/imports/{import_id}/reconcile",
    response_model=ApiResponse[CasReconciliationRunOutput],
)
async def reconcile_cas_import(
    portfolio_id: UUID,
    import_id: UUID,
    body: ReconcileCasImportRequest,
    ctx: AuthenticatedContext = Depends(require_owner),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[CasReconciliationRunOutput]:
    res = await ReconciliationService(db).reconcile_cas_import(
        user_id=ctx.user.id,
        portfolio_id=portfolio_id,
        import_id=import_id,
        tolerance_policy_version=body.tolerance_policy_version,
        include_cost_basis=body.include_cost_basis,
        folio_account_map=body.folio_account_map,
    )
    return ok(
        CasReconciliationRunOutput(
            run_id=res.run_id,
            import_id=res.import_id,
            source_type=res.source_type,
            statement_date=res.statement_date,
            tolerance_policy_version=res.tolerance_policy_version,
            mapping_fingerprint=res.mapping_fingerprint,
            created_count=res.created_count,
            reused_count=res.reused_count,
            preserved_resolved_count=res.preserved_resolved_count,
            counts_by_scope=res.counts_by_scope,
            counts_by_status=res.counts_by_status,
            records=[_to_recon_api_output(r) for r in res.records],
        )
    )
