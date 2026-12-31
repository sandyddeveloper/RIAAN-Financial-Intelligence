"""Repositories for Stage 1 Data Providers, Broker Connections, and External Imports."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.accounting import ExternalImport, ImportRecord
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
