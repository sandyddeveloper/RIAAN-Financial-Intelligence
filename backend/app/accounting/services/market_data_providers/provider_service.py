"""Provider management, BYOK credential rotation, and sync-run read service (Phase A2.4)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.errors import InvalidFinancialValueError
from app.accounting.schemas.market_data_providers import (
    CredentialRotationOutput,
    MarketDataProviderHealthOutput,
    SyncRunOutput,
)
from app.accounting.services.market_data_providers.base import validate_provider_capabilities
from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher
from app.accounting.services.market_data_providers.sanitizer import (
    sanitize_provider_error_summary,
)
from app.core.exceptions import NotFoundError
from app.db.models.accounting import MarketDataProviderCredential, MarketDataSyncRun
from app.db.models.connections import DataProvider


class MarketDataProviderManagementService:
    """Role-safe provider health read models, serialized BYOK rotation, and sync-run queries."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def _get_provider(self, *, provider_code: str) -> DataProvider:
        prov = (
            await self._db.execute(
                select(DataProvider).where(DataProvider.code == provider_code.strip().lower())
            )
        ).scalar_one_or_none()
        if prov is None:
            raise NotFoundError(f"Market data provider {provider_code!r} not found.")
        return prov

    async def _build_health_output(
        self,
        *,
        prov: DataProvider,
        user_id: UUID,
        is_owner: bool,
        user_creds_by_pid: dict[UUID, MarketDataProviderCredential],
        sys_creds_by_pid: dict[UUID, MarketDataProviderCredential],
    ) -> MarketDataProviderHealthOutput:
        caps = validate_provider_capabilities(prov.capabilities_json)
        u_cred = user_creds_by_pid.get(prov.id)
        s_cred = sys_creds_by_pid.get(prov.id)

        user_status: Literal["none", "valid", "invalid"] = (
            "none"
            if u_cred is None
            else ("valid" if u_cred.auth_status == "valid" else "invalid")
        )
        sys_status: Literal["none", "valid", "invalid"] | None = None
        if is_owner:
            sys_status = (
                "none"
                if s_cred is None
                else ("valid" if s_cred.auth_status == "valid" else "invalid")
            )

        effective_state: (
            Literal[
                "not_required",
                "user_byok",
                "system_fallback",
                "blocked_invalid_user_cred",
                "missing",
            ]
            | None
        )
        if not prov.requires_auth:
            effective_state = "not_required"
        elif not is_owner:
            # Never disclose whether a system credential is configured to non-owners.
            effective_state = None
        elif user_status == "valid":
            effective_state = "user_byok"
        elif user_status == "invalid":
            effective_state = "blocked_invalid_user_cred"
        elif sys_status == "valid":
            effective_state = "system_fallback"
        else:
            effective_state = "missing"

        return MarketDataProviderHealthOutput(
            code=prov.code,
            name=prov.name,
            category=prov.category,
            requires_auth=prov.requires_auth,
            is_enabled=prov.is_enabled,
            rate_limit_rpm=prov.rate_limit_rpm,
            circuit_state=prov.circuit_state,  # type: ignore[arg-type]
            cooldown_until=prov.cooldown_until,
            consecutive_failures=prov.consecutive_failures,
            last_success_at=prov.last_success_at,
            last_failure_at=prov.last_failure_at,
            capabilities=caps,
            user_credential_status=user_status,
            system_credential_status=sys_status,
            effective_auth_state=effective_state,
        )

    async def list_providers_health(
        self, *, user_id: UUID, is_owner: bool
    ) -> list[MarketDataProviderHealthOutput]:
        provs = list(
            (await self._db.execute(select(DataProvider).order_by(DataProvider.code.asc())))
            .scalars()
            .all()
        )
        user_creds = {
            c.provider_id: c
            for c in (
                await self._db.execute(
                    select(MarketDataProviderCredential).where(
                        MarketDataProviderCredential.scope_type == "user",
                        MarketDataProviderCredential.user_id == user_id,
                        MarketDataProviderCredential.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        }
        sys_creds: dict[UUID, MarketDataProviderCredential] = {}
        if is_owner:
            sys_creds = {
                c.provider_id: c
                for c in (
                    await self._db.execute(
                        select(MarketDataProviderCredential).where(
                            MarketDataProviderCredential.scope_type == "system",
                            MarketDataProviderCredential.is_active.is_(True),
                        )
                    )
                )
                .scalars()
                .all()
            }

        return [
            await self._build_health_output(
                prov=p,
                user_id=user_id,
                is_owner=is_owner,
                user_creds_by_pid=user_creds,
                sys_creds_by_pid=sys_creds,
            )
            for p in provs
        ]

    async def get_provider_health(
        self, *, provider_code: str, user_id: UUID, is_owner: bool
    ) -> MarketDataProviderHealthOutput:
        prov = await self._get_provider(provider_code=provider_code)
        user_cred = (
            await self._db.execute(
                select(MarketDataProviderCredential).where(
                    MarketDataProviderCredential.provider_id == prov.id,
                    MarketDataProviderCredential.scope_type == "user",
                    MarketDataProviderCredential.user_id == user_id,
                    MarketDataProviderCredential.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()
        sys_cred: MarketDataProviderCredential | None = None
        if is_owner:
            sys_cred = (
                await self._db.execute(
                    select(MarketDataProviderCredential).where(
                        MarketDataProviderCredential.provider_id == prov.id,
                        MarketDataProviderCredential.scope_type == "system",
                        MarketDataProviderCredential.is_active.is_(True),
                    )
                )
            ).scalar_one_or_none()

        return await self._build_health_output(
            prov=prov,
            user_id=user_id,
            is_owner=is_owner,
            user_creds_by_pid={prov.id: user_cred} if user_cred else {},
            sys_creds_by_pid={prov.id: sys_cred} if sys_cred else {},
        )

    async def rotate_user_credential(
        self,
        *,
        provider_code: str,
        user_id: UUID,
        api_key: str,
        keyring: KeyringSecretCipher,
    ) -> CredentialRotationOutput:
        """Atomically rotate a user's BYOK credential under a per-(provider, user) advisory lock."""
        prov = await self._get_provider(provider_code=provider_code)
        if not prov.requires_auth:
            raise InvalidFinancialValueError(
                f"Provider {prov.code!r} does not accept authentication credentials."
            )

        lock_key = f"{prov.id}:{user_id}"
        await self._db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended('riaan:md_cred:' || :k, 0))"),
            {"k": lock_key},
        )

        existing_all = list(
            (
                await self._db.execute(
                    select(MarketDataProviderCredential)
                    .where(
                        MarketDataProviderCredential.provider_id == prov.id,
                        MarketDataProviderCredential.scope_type == "user",
                        MarketDataProviderCredential.user_id == user_id,
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        max_ver = max((c.credential_version for c in existing_all), default=0)
        now = datetime.now(timezone.utc)

        ciphertext, enc_ver = keyring.encrypt(api_key)

        for old in existing_all:
            if old.is_active:
                old.is_active = False
                old.auth_status = "rotated"
                old.rotated_at = now

        new_cred = MarketDataProviderCredential(
            provider_id=prov.id,
            scope_type="user",
            user_id=user_id,
            encrypted_secret=ciphertext,
            credential_version=max_ver + 1,
            encryption_key_version=enc_ver,
            auth_status="valid",
            is_active=True,
            rotated_at=now,
        )
        self._db.add(new_cred)
        await self._db.flush()
        return CredentialRotationOutput(
            provider_code=prov.code,
            credential_version=new_cred.credential_version,
            auth_status="valid",
            rotated_at=now,
        )

    async def deactivate_user_credential(
        self, *, provider_code: str, user_id: UUID
    ) -> None:
        """Deactivate the user's active BYOK credential so system fallback can resume."""
        prov = await self._get_provider(provider_code=provider_code)
        lock_key = f"{prov.id}:{user_id}"
        await self._db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended('riaan:md_cred:' || :k, 0))"),
            {"k": lock_key},
        )
        active = (
            await self._db.execute(
                select(MarketDataProviderCredential)
                .where(
                    MarketDataProviderCredential.provider_id == prov.id,
                    MarketDataProviderCredential.scope_type == "user",
                    MarketDataProviderCredential.user_id == user_id,
                    MarketDataProviderCredential.is_active.is_(True),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if active is None:
            raise NotFoundError("No active user credential found for provider.")
        active.is_active = False
        active.auth_status = "rotated"
        active.rotated_at = datetime.now(timezone.utc)
        await self._db.flush()

    async def list_sync_runs(
        self,
        *,
        user_id: UUID,
        provider_code: str | None = None,
        status_filter: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[SyncRunOutput], int]:
        if from_date is not None and to_date is not None and from_date > to_date:
            raise InvalidFinancialValueError("from_date must not be after to_date.")

        base = (
            select(MarketDataSyncRun, DataProvider.code)
            .join(DataProvider, MarketDataSyncRun.provider_id == DataProvider.id)
            .where(MarketDataSyncRun.user_id == user_id)
        )
        if provider_code is not None:
            prov = await self._get_provider(provider_code=provider_code)
            base = base.where(MarketDataSyncRun.provider_id == prov.id)
        if status_filter is not None:
            base = base.where(MarketDataSyncRun.status == status_filter)
        if from_date is not None:
            start_utc = datetime.combine(from_date, time.min, tzinfo=timezone.utc)
            base = base.where(MarketDataSyncRun.started_at >= start_utc)
        if to_date is not None:
            end_utc = datetime.combine(to_date + timedelta(days=1), time.min, tzinfo=timezone.utc)
            base = base.where(MarketDataSyncRun.started_at < end_utc)

        total = int(
            (await self._db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
        )
        rows = (
            await self._db.execute(
                base.order_by(
                    MarketDataSyncRun.started_at.desc(), MarketDataSyncRun.id.desc()
                )
                .limit(limit)
                .offset(offset)
            )
        ).all()

        return [
            SyncRunOutput(
                sync_run_id=r.id,
                provider_code=p_code,
                run_type=r.run_type,
                status=r.status,
                requested_count=r.requested_count,
                ingested_count=r.ingested_count,
                skipped_count=r.skipped_count,
                error_count=r.error_count,
                from_date=r.from_date,
                to_date=r.to_date,
                sanitized_params_json=r.sanitized_params_json,
                idempotent_replay=False,
                failure_category=r.failure_category,
                error_summary=sanitize_provider_error_summary(r.error_summary),
                started_at=r.started_at,
                completed_at=r.completed_at,
            )
            for r, p_code in rows
        ], total

    async def get_sync_run(self, *, user_id: UUID, sync_run_id: UUID) -> SyncRunOutput:
        row = (
            await self._db.execute(
                select(MarketDataSyncRun, DataProvider.code)
                .join(DataProvider, MarketDataSyncRun.provider_id == DataProvider.id)
                .where(
                    MarketDataSyncRun.id == sync_run_id,
                    MarketDataSyncRun.user_id == user_id,
                )
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError("Market data sync run not found.")
        r, p_code = row
        return SyncRunOutput(
            sync_run_id=r.id,
            provider_code=p_code,
            run_type=r.run_type,
            status=r.status,
            requested_count=r.requested_count,
            ingested_count=r.ingested_count,
            skipped_count=r.skipped_count,
            error_count=r.error_count,
            from_date=r.from_date,
            to_date=r.to_date,
            sanitized_params_json=r.sanitized_params_json,
            idempotent_replay=False,
            failure_category=r.failure_category,
            error_summary=sanitize_provider_error_summary(r.error_summary),
            started_at=r.started_at,
            completed_at=r.completed_at,
        )
