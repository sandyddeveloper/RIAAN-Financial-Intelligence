"""Stage 1 Provider Health, Broker Connection, and Secure Import Foundation Services."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, timedelta
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.errors import InvalidFinancialValueError, PdfPasswordError
from app.accounting.repositories.containers import AccountRepository, PortfolioRepository
from app.accounting.repositories.ingestion import IngestionRepository, ProviderRepository
from app.accounting.schemas.ingestion import (
    BrokerConnectionOutput,
    DataProviderOutput,
    ExternalImportStageOutput,
    ImportRecordOutput,
)
from app.accounting.services.cas_parser import parse_cas_pages
from app.accounting.services.import_dedup import classify_batch_duplicates
from app.accounting.services.import_guards import sanitize_filename, validate_import_payload
from app.accounting.services.import_normalization import (
    _ASSET_REQUIRING_TXN_TYPES,
    normalize_parsed_row,
)
from app.accounting.services.import_parsers import parse_import_bytes
from app.accounting.services.pdf_worker import extract_pdf_pages_async
from app.accounting.services.vault import EncryptedFileVault
from app.core.audit import append_audit_event
from app.core.crypto import SecretCipher, mask_reference
from app.core.exceptions import ConflictError, ForbiddenFinancialOperationError, NotFoundError
from app.core.logging import redact_text
from app.db.models.accounting import ExternalImport, ImportRecord
from app.db.models.connections import BrokerConnection, DataProvider
from app.db.session import get_session_factory

logger = logging.getLogger(__name__)
_PARSER_VERSION = "stage1_raw_v1"


def _to_provider_output(p: DataProvider) -> DataProviderOutput:
    return DataProviderOutput(
        id=p.id,
        code=p.code,
        name=p.name,
        category=p.category,
        base_url=p.base_url,
        requires_auth=p.requires_auth,
        is_read_only=p.is_read_only,
        is_enabled=p.is_enabled,
        rate_limit_rpm=p.rate_limit_rpm,
        circuit_state=p.circuit_state,
        cooldown_until=p.cooldown_until,
        last_success_at=p.last_success_at,
        notes=p.notes,
    )


def _to_connection_output(
    conn: BrokerConnection, *, cipher: SecretCipher
) -> BrokerConnectionOutput:
    masked: str | None = None
    if conn.secret_ref_encrypted:
        try:
            masked = mask_reference(cipher.decrypt(conn.secret_ref_encrypted))
        except ValueError:
            masked = "****"
    return BrokerConnectionOutput(
        id=conn.id,
        broker_code=conn.broker_code,
        label=conn.label,
        access_mode=conn.access_mode,
        capabilities=list(conn.capabilities),
        secret_ref_masked=masked,
        status=conn.status,
        last_synced_at=conn.last_synced_at,
        metadata_json=dict(conn.metadata_json),
    )


def _to_stage_output(
    imp: ExternalImport, *, idempotent_replay: bool = False
) -> ExternalImportStageOutput:
    return ExternalImportStageOutput(
        id=imp.id,
        portfolio_id=imp.portfolio_id,
        account_id=imp.account_id,
        source_type=imp.source_type,
        original_filename=imp.original_filename,
        file_sha256=imp.file_sha256,
        file_size_bytes=imp.file_size_bytes,
        mime_type=imp.mime_type,
        statement_from=imp.statement_from,
        statement_to=imp.statement_to,
        parser_version=imp.parser_version,
        status=imp.status,
        total_rows=imp.total_rows,
        valid_rows=imp.valid_rows,
        duplicate_rows=imp.duplicate_rows,
        error_rows=imp.error_rows,
        committed_rows=imp.committed_rows,
        error_summary=imp.error_summary,
        created_at=imp.created_at,
        idempotent_replay=idempotent_replay,
    )


class ProviderHealthService:
    """Read-only service for DataProvider health and BrokerConnection metadata."""

    def __init__(self, db: AsyncSession, *, cipher: SecretCipher | None = None) -> None:
        self._repo = ProviderRepository(db)
        self._cipher = cipher

    async def list_providers(self, *, enabled_only: bool = False) -> list[DataProviderOutput]:
        rows = await self._repo.list_providers(enabled_only=enabled_only)
        return [_to_provider_output(r) for r in rows]

    async def get_provider_health(self, *, code: str) -> DataProviderOutput:
        row = await self._repo.get_provider_by_code(code=code.strip())
        if row is None:
            raise NotFoundError(f"DataProvider {code!r} not found.")
        return _to_provider_output(row)

    async def list_broker_connections(self, *, user_id: UUID) -> list[BrokerConnectionOutput]:
        if self._cipher is None:
            raise ValueError("SecretCipher is required to list broker connections.")
        rows = await self._repo.list_broker_connections(user_id=user_id)
        for row in rows:
            if row.access_mode != "read_only":
                raise ForbiddenFinancialOperationError(
                    "Non-read-only broker connection detected and blocked."
                )
        return [_to_connection_output(r, cipher=self._cipher) for r in rows]


class ImportFoundationService:
    """Secure raw-body import staging, Fernet vault storage, and failed-audit persistence."""

    def __init__(
        self,
        db: AsyncSession,
        *,
        cipher: SecretCipher,
        vault: EncryptedFileVault,
    ) -> None:
        self._db = db
        self._cipher = cipher
        self._vault = vault
        self._repo = IngestionRepository(db)
        self._port_repo = PortfolioRepository(db)
        self._acct_repo = AccountRepository(db)

    async def _persist_failed_import_audit(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID | None,
        source_type: str,
        original_filename: str | None,
        file_sha256: str,
        file_size_bytes: int,
        mime_type: str | None,
        statement_from: date | None,
        statement_to: date | None,
        error_summary: str,
    ) -> None:
        """Persist a FAILED ExternalImport + audit event in an isolated committed transaction."""
        safe_name: str | None = None
        if original_filename:
            try:
                safe_name = sanitize_filename(original_filename)
            except InvalidFinancialValueError:
                safe_name = original_filename.replace("\\", "/").rsplit("/", 1)[-1][:120] or "rejected"

        norm_source = source_type if len(source_type) <= 24 else source_type[:24]
        valid_sources = {
            "groww_csv", "groww_xlsx", "groww_pdf", "cas_cams", "cas_kfintech",
            "cas_nsdl_cdsl", "generic_csv", "generic_xlsx", "broker_sync", "manual_nav",
        }
        if norm_source not in valid_sources:
            norm_source = "generic_csv"

        redacted_err = redact_text(error_summary)[:500]
        factory = get_session_factory()
        try:
            async with factory() as audit_session:
                async with audit_session.begin():
                    imp_id = uuid4()
                    failed_row = ExternalImport(
                        id=imp_id,
                        user_id=user_id,
                        portfolio_id=portfolio_id,
                        account_id=account_id,
                        source_type=norm_source,
                        original_filename=safe_name,
                        file_sha256=file_sha256,
                        file_size_bytes=max(0, file_size_bytes),
                        mime_type=(mime_type or "application/octet-stream")[:100],
                        vault_path_encrypted=None,
                        statement_from=statement_from,
                        statement_to=statement_to,
                        parser_version=_PARSER_VERSION,
                        status="FAILED",
                        error_summary=redacted_err,
                    )
                    audit_session.add(failed_row)
                    await audit_session.flush()
                    await append_audit_event(
                        audit_session,
                        event_type="import_failed",
                        actor_type="user",
                        actor_id=user_id,
                        resource_type="external_import",
                        resource_id=str(imp_id),
                        action_metadata={
                            "source_type": norm_source,
                            "file_sha256": file_sha256,
                            "error": redacted_err,
                        },
                    )
        except IntegrityError:
            # If the exact same failed file_sha256 was already recorded, do not mask original error.
            logger.info(
                "Skipped duplicate failed-import audit record for existing file_sha256."
            )

    async def stage_raw_upload(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID | None,
        source_type: str,
        original_filename: str | None,
        mime_type: str | None,
        statement_from: date | None,
        statement_to: date | None,
        raw_bytes: bytes,
    ) -> ExternalImportStageOutput:
        """Validate, hash, deduplicate, and Fernet-encrypt an uploaded financial file."""
        portfolio = await self._port_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")

        if account_id is not None:
            acct = await self._acct_repo.get_by_id(
                user_id=user_id, portfolio_id=portfolio.id, account_id=account_id
            )
            if acct is None:
                raise NotFoundError("Account not found in portfolio.")

        if (
            statement_from is not None
            and statement_to is not None
            and statement_to < statement_from
        ):
            raise InvalidFinancialValueError(
                "statement_to must be greater than or equal to statement_from."
            )

        file_sha256 = hashlib.sha256(raw_bytes).hexdigest()

        # Serialize concurrent uploads of the same (user_id, file_sha256) and coordinate with vault cleanup.
        await self._repo.acquire_import_sha_lock(user_id=user_id, file_sha256=file_sha256)
        await self._repo.acquire_vault_shared_lock(user_id=user_id)

        # Check batch-level SHA-256 deduplication before vault/guard writes.
        existing = await self._repo.get_import_by_sha256(
            user_id=user_id, file_sha256=file_sha256
        )
        retry_failed_row: ExternalImport | None = None
        if existing is not None:
            if existing.portfolio_id != portfolio.id or existing.account_id != account_id:
                raise ConflictError(
                    "A file with this SHA-256 already exists in another portfolio or account scope."
                )
            if existing.status != "FAILED":
                return _to_stage_output(existing, idempotent_replay=True)
            if not await self._is_safely_retryable_failed_import(existing):
                raise ConflictError(
                    "This failed import already has staged records, processing counters, "
                    "or an existing vault file and cannot be retried in place."
                )
            retry_failed_row = existing

        # Validate file guards (filename, MIME, magic bytes, macros, formulas).
        try:
            clean_name, norm_mime = validate_import_payload(
                source_type=source_type,
                original_filename=original_filename,
                mime_type=mime_type,
                data=raw_bytes,
            )
        except InvalidFinancialValueError as exc:
            if retry_failed_row is None:
                await self._persist_failed_import_audit(
                    user_id=user_id,
                    portfolio_id=portfolio.id,
                    account_id=account_id,
                    source_type=source_type,
                    original_filename=original_filename,
                    file_sha256=file_sha256,
                    file_size_bytes=len(raw_bytes),
                    mime_type=mime_type,
                    statement_from=statement_from,
                    statement_to=statement_to,
                    error_summary=str(exc),
                )
            raise

        rel_path, encrypted_vault_token = self._vault.write_encrypted(
            user_id=user_id, plaintext_bytes=raw_bytes, cipher=self._cipher
        )
        try:
            if retry_failed_row is not None:
                retry_failed_row.source_type = source_type
                retry_failed_row.original_filename = clean_name
                retry_failed_row.mime_type = norm_mime
                retry_failed_row.vault_path_encrypted = encrypted_vault_token
                retry_failed_row.statement_from = statement_from
                retry_failed_row.statement_to = statement_to
                retry_failed_row.parser_version = _PARSER_VERSION
                retry_failed_row.status = "UPLOADED"
                retry_failed_row.error_summary = None
                saved = retry_failed_row
                event_type = "import_retried_and_staged"
            else:
                row = ExternalImport(
                    user_id=user_id,
                    portfolio_id=portfolio.id,
                    account_id=account_id,
                    source_type=source_type,
                    original_filename=clean_name,
                    file_sha256=file_sha256,
                    file_size_bytes=len(raw_bytes),
                    mime_type=norm_mime,
                    vault_path_encrypted=encrypted_vault_token,
                    statement_from=statement_from,
                    statement_to=statement_to,
                    parser_version=_PARSER_VERSION,
                    status="UPLOADED",
                )
                saved = await self._repo.add_import(row)
                event_type = "import_staged"

            await append_audit_event(
                self._db,
                event_type=event_type,
                actor_type="user",
                actor_id=user_id,
                resource_type="external_import",
                resource_id=str(saved.id),
                action_metadata={
                    "source_type": source_type,
                    "parser_version": _PARSER_VERSION,
                    "file_size_bytes": len(raw_bytes),
                },
            )
            await self._db.flush()
        except IntegrityError as exc:
            self._vault.delete_relative_path(rel_path)
            await self._db.rollback()
            raced = await self._repo.get_import_by_sha256(
                user_id=user_id, file_sha256=file_sha256
            )
            if raced is not None:
                if (
                    raced.portfolio_id == portfolio.id
                    and raced.account_id == account_id
                    and raced.status != "FAILED"
                ):
                    return _to_stage_output(raced, idempotent_replay=True)
                if (
                    raced.portfolio_id != portfolio.id
                    or raced.account_id != account_id
                    or (
                        raced.status == "FAILED"
                        and not await self._is_safely_retryable_failed_import(raced)
                    )
                ):
                    raise ConflictError(
                        "A file with this SHA-256 already exists in another scope or as a non-retryable failed import."
                    ) from exc
            raise
        except Exception:
            self._vault.delete_relative_path(rel_path)
            raise

        logger.info(
            "Staged import batch_id=%s source_type=%s parser_version=%s size_bytes=%d",
            saved.id,
            source_type,
            _PARSER_VERSION,
            len(raw_bytes),
        )
        return _to_stage_output(saved, idempotent_replay=False)

    async def _is_safely_retryable_failed_import(self, existing: ExternalImport) -> bool:
        """Allow in-place retry only for pre-vault validation failures with zero staged state."""
        if existing.status != "FAILED":
            return False
        if existing.vault_path_encrypted is not None:
            return False
        if any(
            count != 0
            for count in (
                existing.total_rows,
                existing.valid_rows,
                existing.duplicate_rows,
                existing.error_rows,
                existing.committed_rows,
            )
        ):
            return False
        if existing.committed_at is not None or bool(existing.summary_json):
            return False
        return not await self._repo.has_import_records(import_id=existing.id)

    async def get_import(
        self, *, user_id: UUID, portfolio_id: UUID, import_id: UUID
    ) -> ExternalImportStageOutput:
        portfolio = await self._port_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")
        row = await self._repo.get_import_by_id(
            user_id=user_id, portfolio_id=portfolio.id, import_id=import_id
        )
        if row is None:
            raise NotFoundError("ExternalImport not found.")
        return _to_stage_output(row)

    async def list_imports(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ExternalImportStageOutput]:
        portfolio = await self._port_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")
        rows = await self._repo.list_imports(
            user_id=user_id,
            portfolio_id=portfolio.id,
            status=status,
            limit=limit,
            offset=offset,
        )
        return [_to_stage_output(r) for r in rows]

    async def list_import_records(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        import_id: UUID,
        status: str | None = None,
        record_kind: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ImportRecordOutput]:
        portfolio = await self._port_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")
        imp = await self._repo.get_import_by_id(
            user_id=user_id, portfolio_id=portfolio.id, import_id=import_id
        )
        if imp is None:
            raise NotFoundError("ExternalImport not found.")
        rows = await self._repo.list_import_records(
            user_id=user_id,
            portfolio_id=portfolio.id,
            import_id=imp.id,
            status=status,
            record_kind=record_kind,
            limit=limit,
            offset=offset,
        )
        return [
            ImportRecordOutput(
                id=r.id,
                import_id=r.import_id,
                portfolio_id=r.portfolio_id,
                row_number=r.row_number,
                record_kind=r.record_kind,
                status=r.status,
                candidate_dedup_hash=r.candidate_dedup_hash,
                posted_txn_id=r.posted_txn_id,
                normalized_json=r.normalized_json,
                validation_errors_json=r.validation_errors_json,
                created_at=r.created_at,
            )
            for r in rows
        ]

    async def cleanup_orphan_vault_files(self, *, user_id: UUID) -> int:
        await self._repo.acquire_vault_exclusive_lock(user_id=user_id)
        tokens = await self._repo.list_encrypted_vault_paths(user_id=user_id)
        referenced: set[str] = set()
        for tok in tokens:
            try:
                referenced.add(self._cipher.decrypt(tok))
            except ValueError as exc:
                # Fail closed: never delete vault files when any DB reference cannot be verified.
                raise InvalidFinancialValueError(
                    "Cannot verify vault file references; aborting orphan cleanup."
                ) from exc
        return self._vault.cleanup_orphans(user_id=user_id, referenced_rel_paths=referenced)

    async def parse_and_normalize_import(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        import_id: UUID,
        pdf_password: str | None = None,
    ) -> ExternalImportStageOutput:
        """Decrypt a staged vault file in memory, parse, normalize, and classify duplicates."""
        portfolio = await self._port_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")

        # Stage 2 uses only the import-row lock (SELECT ... FOR UPDATE) so unrelated
        # portfolio operations are never blocked during parsing and instrument lookup.
        imp = await self._repo.get_import_for_update(
            user_id=user_id, portfolio_id=portfolio.id, import_id=import_id
        )
        if imp is None:
            raise NotFoundError("ExternalImport not found.")

        if imp.status == "VALIDATED" and await self._repo.has_import_records(import_id=imp.id):
            return _to_stage_output(imp, idempotent_replay=True)

        if imp.status != "UPLOADED" or not imp.vault_path_encrypted:
            raise ConflictError(
                f"Import {imp.id} in status {imp.status!r} cannot be parsed."
            )

        imp_id = imp.id
        port_id = portfolio.id
        is_cas = imp.source_type in {"cas_cams", "cas_kfintech", "cas_nsdl_cdsl"}
        if pdf_password is not None and not is_cas:
            raise InvalidFinancialValueError(
                "X-PDF-Password header is only supported for CAS PDF imports."
            )

        parser_version_override: str | None = None
        try:
            raw_bytes = self._vault.read_decrypted(
                encrypted_path_token=imp.vault_path_encrypted, cipher=self._cipher
            )
            if is_cas:
                pages = await extract_pdf_pages_async(
                    data=raw_bytes, password=pdf_password
                )
                cas_result = parse_cas_pages(source_type=imp.source_type, pages=pages)
                raw_rows = cas_result.rows
                parser_version_override = cas_result.parser_version
                if imp.statement_from is None and cas_result.statement_from is not None:
                    imp.statement_from = cas_result.statement_from
                if imp.statement_to is None and cas_result.statement_to is not None:
                    imp.statement_to = cas_result.statement_to
            else:
                raw_rows = parse_import_bytes(source_type=imp.source_type, data=raw_bytes)
        except PdfPasswordError as exc:
            await self._db.rollback()
            await self._record_password_parse_audit(
                user_id=user_id,
                import_id=imp_id,
                error_summary=str(exc),
            )
            raise
        except Exception as exc:
            await self._db.rollback()
            await self._mark_parse_failed(
                user_id=user_id,
                portfolio_id=port_id,
                import_id=imp_id,
                error_summary=str(exc),
            )
            raise
        finally:
            pdf_password = None  # Best-effort reference clearing

        normalized_rows = [normalize_parsed_row(r) for r in raw_rows]

        for row in normalized_rows:
            as_of_date = row.trade_date or row.statement_date
            if not row.is_valid or not row.instrument_hints or as_of_date is None:
                continue
            ambiguous = False
            resolved_id: UUID | None = None
            for id_type, id_val in row.instrument_hints:
                inst_id, is_ambig = await self._repo.resolve_instrument_identifier(
                    id_type=id_type, id_value=id_val, as_of_date=as_of_date
                )
                if is_ambig:
                    ambiguous = True
                    break
                if inst_id is not None:
                    resolved_id = inst_id
                    break
            if ambiguous:
                row.add_error(
                    "AMBIGUOUS_INSTRUMENT",
                    "Multiple active instruments matched external identifier.",
                )
                row.status = "INVALID"
            elif resolved_id is not None:
                row.instrument_id = resolved_id
            elif (
                row.txn_type in _ASSET_REQUIRING_TXN_TYPES
                or row.record_kind == "holding_snapshot"
            ):
                row.add_error(
                    "UNRESOLVED_INSTRUMENT",
                    "Could not resolve financial instrument from provided identifiers.",
                )
                row.status = "INVALID"

        if imp.account_id is not None:
            existing_ext_refs = await self._repo.get_non_reversed_external_refs(
                user_id=user_id, portfolio_id=portfolio.id, account_id=imp.account_id
            )
            existing_economic_counts = await self._repo.get_non_reversed_economic_counts(
                user_id=user_id, portfolio_id=portfolio.id, account_id=imp.account_id
            )
            dates = [r.trade_date for r in normalized_rows if r.trade_date is not None]
            fuzzy_candidates = (
                await self._repo.get_fuzzy_ledger_candidates(
                    user_id=user_id,
                    portfolio_id=portfolio.id,
                    account_id=imp.account_id,
                    min_date=min(dates) - timedelta(days=1),
                    max_date=max(dates) + timedelta(days=1),
                )
                if dates
                else []
            )
        else:
            existing_ext_refs = {}
            existing_economic_counts = {}
            fuzzy_candidates = []

        classify_batch_duplicates(
            rows=normalized_rows,
            portfolio_id=portfolio.id,
            account_id=imp.account_id,
            source_type=imp.source_type,
            existing_ext_refs=existing_ext_refs,
            existing_economic_counts=existing_economic_counts,
            fuzzy_candidates=fuzzy_candidates,
        )

        record_models: list[ImportRecord] = []
        valid_count = 0
        dup_count = 0
        err_count = 0
        for raw_row, norm_row in zip(raw_rows, normalized_rows, strict=True):
            if norm_row.status == "VALID":
                valid_count += 1
            elif norm_row.status in {"DUPLICATE_EXACT", "DUPLICATE_SUSPECTED"}:
                dup_count += 1
            else:
                err_count += 1

            record_models.append(
                ImportRecord(
                    import_id=imp.id,
                    user_id=user_id,
                    portfolio_id=portfolio.id,
                    row_number=norm_row.row_number,
                    record_kind=norm_row.record_kind,
                    raw_payload_encrypted=self._cipher.encrypt(
                        json.dumps(raw_row.raw_fields, sort_keys=True)
                    ),
                    normalized_json=norm_row.to_normalized_json(),
                    candidate_dedup_hash=norm_row.candidate_dedup_hash,
                    status=norm_row.status,
                    validation_errors_json=norm_row.validation_errors,
                )
            )

        await self._repo.add_import_records(record_models)
        imp.total_rows = len(record_models)
        imp.valid_rows = valid_count
        imp.duplicate_rows = dup_count
        imp.error_rows = err_count
        imp.parser_version = parser_version_override or "stage2_norm_v1"
        imp.status = "VALIDATED"
        imp.error_summary = None

        await append_audit_event(
            self._db,
            event_type="import_parsed_and_validated",
            actor_type="user",
            actor_id=user_id,
            resource_type="external_import",
            resource_id=str(imp.id),
            action_metadata={
                "total_rows": imp.total_rows,
                "valid_rows": imp.valid_rows,
                "duplicate_rows": imp.duplicate_rows,
                "error_rows": imp.error_rows,
                "parser_version": imp.parser_version,
            },
        )
        await self._db.flush()
        return _to_stage_output(imp, idempotent_replay=False)

    async def _record_password_parse_audit(
        self, *, user_id: UUID, import_id: UUID, error_summary: str
    ) -> None:
        """Record a sanitized password-failure audit event without mutating import status."""
        factory = get_session_factory()
        async with factory() as audit_session:
            await append_audit_event(
                audit_session,
                event_type="import_parse_failed",
                actor_type="user",
                actor_id=user_id,
                resource_type="external_import",
                resource_id=str(import_id),
                action_metadata={
                    "failure_category": "PDF_PASSWORD_ERROR",
                    "error_summary": redact_text(error_summary)[:200],
                },
            )
            await audit_session.commit()

    async def _mark_parse_failed(
        self, *, user_id: UUID, portfolio_id: UUID, import_id: UUID, error_summary: str
    ) -> None:
        factory = get_session_factory()
        async with factory() as audit_session:
            row = await IngestionRepository(audit_session).get_import_by_id(
                user_id=user_id, portfolio_id=portfolio_id, import_id=import_id
            )
            if row is not None and row.status == "UPLOADED":
                row.status = "FAILED"
                row.error_summary = redact_text(error_summary)[:500]
                await append_audit_event(
                    audit_session,
                    event_type="import_parse_failed",
                    actor_type="user",
                    actor_id=user_id,
                    resource_type="external_import",
                    resource_id=str(row.id),
                    action_metadata={"error_summary": row.error_summary},
                )
                await audit_session.commit()
