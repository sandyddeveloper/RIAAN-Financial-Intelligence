"""Repositories for Stage 1 Data Providers, Broker Connections, and External Imports."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, delete, exists, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.services.import_dedup import (
    EconomicTupleKey,
    ExistingLedgerCandidate,
    build_economic_tuple_key,
)
from app.db.models.accounting import (
    CorporateAction,
    CorporateActionApplication,
    ExternalImport,
    FinancialInstrument,
    ImportRecord,
    InstrumentIdentifier,
    ReconciliationRecord,
    Transaction,
    TransactionEntry,
)
from app.db.models.connections import BrokerConnection, DataProvider


class ProviderRepository:
    """Read-only repository for ``DataProvider`` and ``BrokerConnection`` metadata."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def list_providers(self, *, enabled_only: bool = False) -> list[DataProvider]:
        stmt = select(DataProvider)
        if enabled_only:
            stmt = stmt.where(DataProvider.is_enabled.is_(True))
        stmt = stmt.order_by(DataProvider.code.asc(), DataProvider.id.asc())
        return list((await self._db.execute(stmt)).scalars().all())

    async def get_provider_by_code(self, *, code: str) -> DataProvider | None:
        stmt = select(DataProvider).where(DataProvider.code == code)
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def list_broker_connections(self, *, user_id: UUID) -> list[BrokerConnection]:
        stmt = (
            select(BrokerConnection)
            .where(BrokerConnection.user_id == user_id)
            .order_by(BrokerConnection.broker_code.asc(), BrokerConnection.id.asc())
        )
        return list((await self._db.execute(stmt)).scalars().all())


class IngestionRepository:
    """Ownership-scoped repository for ``ExternalImport`` staging records."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get_import_by_sha256(
        self, *, user_id: UUID, file_sha256: str
    ) -> ExternalImport | None:
        stmt = select(ExternalImport).where(
            ExternalImport.user_id == user_id,
            ExternalImport.file_sha256 == file_sha256,
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_import_by_id(
        self, *, user_id: UUID, portfolio_id: UUID, import_id: UUID
    ) -> ExternalImport | None:
        stmt = select(ExternalImport).where(
            ExternalImport.id == import_id,
            ExternalImport.user_id == user_id,
            ExternalImport.portfolio_id == portfolio_id,
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def list_encrypted_vault_paths(self, *, user_id: UUID | None = None) -> list[str]:
        stmt = select(ExternalImport.vault_path_encrypted).where(
            ExternalImport.vault_path_encrypted.is_not(None)
        )
        if user_id is not None:
            stmt = stmt.where(ExternalImport.user_id == user_id)
        return [p for p in (await self._db.execute(stmt)).scalars().all() if p]

    async def acquire_import_sha_lock(self, *, user_id: UUID, file_sha256: str) -> None:
        """Serialize concurrent uploads of the same ``(user_id, file_sha256)``."""
        await self._db.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('riaan:import_sha:' || :key, 0)"
                ")"
            ),
            {"key": f"{user_id}:{file_sha256}"},
        )

    async def acquire_vault_shared_lock(self, *, user_id: UUID) -> None:
        """Acquire shared vault lock during active upload writes (allows concurrent uploads)."""
        await self._db.execute(
            text(
                "SELECT pg_advisory_xact_lock_shared("
                "hashtextextended('riaan:vault:' || :key, 0)"
                ")"
            ),
            {"key": str(user_id)},
        )

    async def acquire_vault_exclusive_lock(self, *, user_id: UUID) -> None:
        """Acquire exclusive vault lock for orphan cleanup (waits for active uploads)."""
        await self._db.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('riaan:vault:' || :key, 0)"
                ")"
            ),
            {"key": str(user_id)},
        )

    async def add_import(self, row: ExternalImport) -> ExternalImport:
        self._db.add(row)
        await self._db.flush()
        return row

    async def has_import_records(self, *, import_id: UUID) -> bool:
        """Return True if any staged ``ImportRecord`` rows exist for ``import_id``."""
        stmt = select(ImportRecord.id).where(ImportRecord.import_id == import_id).limit(1)
        return (await self._db.execute(stmt)).scalar_one_or_none() is not None

    async def delete_import_records(self, *, import_id: UUID) -> None:
        await self._db.execute(delete(ImportRecord).where(ImportRecord.import_id == import_id))

    async def get_import_records_for_update(self, *, import_id: UUID) -> list[ImportRecord]:
        stmt = (
            select(ImportRecord)
            .where(ImportRecord.import_id == import_id)
            .order_by(ImportRecord.row_number.asc())
            .with_for_update()
        )
        return list((await self._db.execute(stmt)).scalars().all())

    async def has_applied_dividend_ca(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID,
        instrument_id: UUID,
        min_date: date,
        max_date: date,
    ) -> bool:
        stmt = (
            select(CorporateActionApplication.id)
            .join(
                CorporateAction,
                CorporateAction.id == CorporateActionApplication.corporate_action_id,
            )
            .where(
                CorporateActionApplication.user_id == user_id,
                CorporateActionApplication.portfolio_id == portfolio_id,
                CorporateActionApplication.account_id == account_id,
                CorporateActionApplication.application_status == "APPLIED",
                CorporateAction.instrument_id == instrument_id,
                CorporateAction.action_type == "DIVIDEND",
                CorporateAction.ex_date >= min_date,
                CorporateAction.ex_date <= max_date,
            )
            .limit(1)
        )
        return (await self._db.execute(stmt)).scalar_one_or_none() is not None

    async def get_reconciliation_by_run_key(
        self, *, portfolio_id: UUID, run_key_sha256: str
    ) -> ReconciliationRecord | None:
        stmt = (
            select(ReconciliationRecord)
            .where(
                ReconciliationRecord.portfolio_id == portfolio_id,
                ReconciliationRecord.run_key_sha256 == run_key_sha256,
            )
            .with_for_update()
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_reconciliation_for_update(
        self, *, user_id: UUID, portfolio_id: UUID, record_id: UUID
    ) -> ReconciliationRecord | None:
        stmt = (
            select(ReconciliationRecord)
            .where(
                ReconciliationRecord.id == record_id,
                ReconciliationRecord.user_id == user_id,
                ReconciliationRecord.portfolio_id == portfolio_id,
            )
            .with_for_update()
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def add_reconciliation_record(
        self, record: ReconciliationRecord
    ) -> ReconciliationRecord:
        self._db.add(record)
        await self._db.flush()
        return record

    async def list_imports(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ExternalImport]:
        stmt = select(ExternalImport).where(
            ExternalImport.user_id == user_id,
            ExternalImport.portfolio_id == portfolio_id,
        )
        if status is not None:
            stmt = stmt.where(ExternalImport.status == status)
        stmt = (
            stmt.order_by(ExternalImport.created_at.desc(), ExternalImport.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list((await self._db.execute(stmt)).scalars().all())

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
    ) -> list[ImportRecord]:
        stmt = select(ImportRecord).where(
            ImportRecord.user_id == user_id,
            ImportRecord.portfolio_id == portfolio_id,
            ImportRecord.import_id == import_id,
        )
        if status is not None:
            stmt = stmt.where(ImportRecord.status == status)
        if record_kind is not None:
            stmt = stmt.where(ImportRecord.record_kind == record_kind)
        stmt = stmt.order_by(ImportRecord.row_number.asc()).limit(limit).offset(offset)
        return list((await self._db.execute(stmt)).scalars().all())

    async def list_reconciliation_records(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        status: str | None = None,
        reconciliation_scope: str | None = None,
        run_id: UUID | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ReconciliationRecord]:
        stmt = select(ReconciliationRecord).where(
            ReconciliationRecord.user_id == user_id,
            ReconciliationRecord.portfolio_id == portfolio_id,
        )
        if status is not None:
            stmt = stmt.where(ReconciliationRecord.status == status)
        if reconciliation_scope is not None:
            stmt = stmt.where(
                ReconciliationRecord.reconciliation_scope == reconciliation_scope
            )
        if run_id is not None:
            stmt = stmt.where(ReconciliationRecord.run_id == run_id)
        stmt = (
            stmt.order_by(
                ReconciliationRecord.as_of_date.desc(),
                ReconciliationRecord.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
        return list((await self._db.execute(stmt)).scalars().all())

    async def add_import_records(self, rows: list[ImportRecord]) -> None:
        self._db.add_all(rows)
        await self._db.flush()

    async def get_import_for_update(
        self, *, user_id: UUID, portfolio_id: UUID, import_id: UUID
    ) -> ExternalImport | None:
        stmt = (
            select(ExternalImport)
            .where(
                ExternalImport.id == import_id,
                ExternalImport.user_id == user_id,
                ExternalImport.portfolio_id == portfolio_id,
            )
            .with_for_update()
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def resolve_instrument_identifier(
        self, *, id_type: str, id_value: str, as_of_date: date
    ) -> tuple[UUID | None, bool]:
        """Resolve an external identifier to ``(instrument_id, is_ambiguous)``."""
        if id_type == "canonical_symbol":
            stmt = select(FinancialInstrument.id).where(
                FinancialInstrument.canonical_symbol == id_value,
                FinancialInstrument.is_active.is_(True),
            )
            ids = list((await self._db.execute(stmt)).scalars().all())
            if len(ids) == 1:
                return ids[0], False
            if len(ids) > 1:
                return None, True
            return None, False

        stmt = select(
            InstrumentIdentifier.instrument_id,
            InstrumentIdentifier.is_primary,
        ).where(
            InstrumentIdentifier.id_type == id_type,
            InstrumentIdentifier.id_value == id_value,
            InstrumentIdentifier.effective_from <= as_of_date,
            or_(
                InstrumentIdentifier.effective_to.is_(None),
                InstrumentIdentifier.effective_to >= as_of_date,
            ),
        )
        rows = (await self._db.execute(stmt)).all()
        if not rows:
            return None, False
        distinct_ids = {r.instrument_id for r in rows}
        if len(distinct_ids) == 1:
            return next(iter(distinct_ids)), False
        primary_ids = {r.instrument_id for r in rows if r.is_primary}
        if len(primary_ids) == 1:
            return next(iter(primary_ids)), False
        return None, True

    async def get_non_reversed_external_refs(
        self, *, user_id: UUID, portfolio_id: UUID, account_id: UUID
    ) -> dict[tuple[str, str], list[ExistingLedgerCandidate]]:
        from sqlalchemy.orm import aliased

        rev = aliased(Transaction)
        asset_entry = aliased(TransactionEntry)
        stmt = (
            select(
                Transaction.id,
                Transaction.source_type,
                Transaction.external_ref_id,
                Transaction.txn_type,
                Transaction.trade_date,
                Transaction.currency,
                Transaction.net_amount,
                asset_entry.instrument_id,
                asset_entry.quantity,
                asset_entry.unit_price,
            )
            .outerjoin(
                asset_entry,
                and_(
                    asset_entry.transaction_id == Transaction.id,
                    asset_entry.entry_account_type == "ASSET_POSITION",
                    asset_entry.instrument_id.is_not(None),
                ),
            )
            .where(
                Transaction.user_id == user_id,
                Transaction.portfolio_id == portfolio_id,
                Transaction.account_id == account_id,
                Transaction.is_reversal.is_(False),
                Transaction.external_ref_id.is_not(None),
                ~exists().where(rev.reverses_txn_id == Transaction.id),
            )
        )
        grouped: dict[tuple[str, str], list[ExistingLedgerCandidate]] = {}
        for r in (await self._db.execute(stmt)).all():
            key = (r.source_type, r.external_ref_id)
            grouped.setdefault(key, []).append(
                ExistingLedgerCandidate(
                    txn_id=r.id,
                    source_type=r.source_type,
                    external_ref_id=r.external_ref_id,
                    instrument_id=r.instrument_id,
                    txn_type=r.txn_type,
                    trade_date=r.trade_date,
                    currency=r.currency,
                    net_amount=r.net_amount,
                    quantity=r.quantity if r.quantity is not None else Decimal("0"),
                    unit_price=r.unit_price if r.unit_price is not None else Decimal("0"),
                )
            )
        return grouped

    async def get_non_reversed_economic_counts(
        self, *, user_id: UUID, portfolio_id: UUID, account_id: UUID
    ) -> dict[EconomicTupleKey, int]:
        from sqlalchemy.orm import aliased

        rev = aliased(Transaction)
        asset_entry = aliased(TransactionEntry)
        stmt = (
            select(
                Transaction.id,
                Transaction.txn_type,
                Transaction.trade_date,
                Transaction.currency,
                Transaction.net_amount,
                asset_entry.instrument_id,
                asset_entry.quantity,
                asset_entry.unit_price,
            )
            .outerjoin(
                asset_entry,
                and_(
                    asset_entry.transaction_id == Transaction.id,
                    asset_entry.entry_account_type == "ASSET_POSITION",
                    asset_entry.instrument_id.is_not(None),
                ),
            )
            .where(
                Transaction.user_id == user_id,
                Transaction.portfolio_id == portfolio_id,
                Transaction.account_id == account_id,
                Transaction.is_reversal.is_(False),
                ~exists().where(rev.reverses_txn_id == Transaction.id),
            )
        )
        counts: dict[EconomicTupleKey, int] = {}
        for r in (await self._db.execute(stmt)).all():
            qty = r.quantity if r.quantity is not None else Decimal("0")
            price = r.unit_price if r.unit_price is not None else Decimal("0")
            key = build_economic_tuple_key(
                portfolio_id=portfolio_id,
                account_id=account_id,
                instrument_id=r.instrument_id,
                txn_type=r.txn_type,
                trade_date=r.trade_date,
                quantity=qty,
                unit_price=price,
                net_amount=r.net_amount,
                currency=r.currency,
            )
            counts[key] = counts.get(key, 0) + 1
        return counts

    async def get_fuzzy_ledger_candidates(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID,
        min_date: date,
        max_date: date,
    ) -> list[ExistingLedgerCandidate]:
        from sqlalchemy.orm import aliased

        rev = aliased(Transaction)
        asset_entry = aliased(TransactionEntry)
        stmt = (
            select(
                Transaction.id,
                Transaction.source_type,
                Transaction.external_ref_id,
                Transaction.txn_type,
                Transaction.trade_date,
                Transaction.currency,
                Transaction.net_amount,
                asset_entry.instrument_id,
            )
            .outerjoin(
                asset_entry,
                and_(
                    asset_entry.transaction_id == Transaction.id,
                    asset_entry.entry_account_type == "ASSET_POSITION",
                    asset_entry.instrument_id.is_not(None),
                ),
            )
            .where(
                Transaction.user_id == user_id,
                Transaction.portfolio_id == portfolio_id,
                Transaction.account_id == account_id,
                Transaction.is_reversal.is_(False),
                Transaction.trade_date >= min_date,
                Transaction.trade_date <= max_date,
                ~exists().where(rev.reverses_txn_id == Transaction.id),
            )
        )
        return [
            ExistingLedgerCandidate(
                txn_id=r.id,
                source_type=r.source_type,
                external_ref_id=r.external_ref_id,
                instrument_id=r.instrument_id,
                txn_type=r.txn_type,
                trade_date=r.trade_date,
                currency=r.currency,
                net_amount=r.net_amount,
            )
            for r in (await self._db.execute(stmt)).all()
        ]
