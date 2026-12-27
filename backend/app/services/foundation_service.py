"""Foundation domain services: user settings, read-only broker metadata, providers, system config."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import append_audit_event
from app.core.crypto import SecretCipher
from app.core.exceptions import (
    ConflictError,
    ForbiddenFinancialOperationError,
    NotFoundError,
    ValidationDomainError,
)
from app.core.security import assert_capabilities_read_only
from app.db.models.connections import BrokerConnection, DataProvider
from app.db.models.system_config import SystemConfig
from app.db.models.user import UserSettings

_SUPPORTED_BROKER_CODES = frozenset({"groww", "manual_csv", "cas_import", "zerodha", "dhan"})
_IMMUTABLE_CONFIG_KEYS = frozenset({"autonomy_mode"})


async def get_or_create_user_settings(db: AsyncSession, *, user_id: UUID) -> UserSettings:
    settings = (
        await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    ).scalar_one_or_none()
    if settings is None:
        settings = UserSettings(user_id=user_id)
        db.add(settings)
        await db.flush()
    return settings


async def update_user_settings(
    db: AsyncSession,
    *,
    user_id: UUID,
    base_currency: str | None = None,
    timezone_name: str | None = None,
    risk_profile: str | None = None,
    preferred_local_model: str | None = None,
    preferences: dict[str, Any] | None = None,
) -> UserSettings:
    row = await get_or_create_user_settings(db, user_id=user_id)
    changed: list[str] = []
    if base_currency is not None:
        row.base_currency = base_currency.upper()
        changed.append("base_currency")
    if timezone_name is not None:
        row.timezone = timezone_name.strip()
        changed.append("timezone")
    if risk_profile is not None:
        row.risk_profile = risk_profile
        changed.append("risk_profile")
    if preferred_local_model is not None:
        row.preferred_local_model = preferred_local_model.strip() or None
        changed.append("preferred_local_model")
    if preferences is not None:
        row.preferences = preferences
        changed.append("preferences")

    await db.flush()
    await append_audit_event(
        db,
        event_type="settings.updated",
        actor_type="user",
        actor_id=user_id,
        resource_type="user_settings",
        resource_id=str(row.id),
        action_metadata={"fields": changed},
    )
    return row


async def create_broker_connection(
    db: AsyncSession,
    cipher: SecretCipher,
    *,
    user_id: UUID,
    broker_code: str,
    label: str,
    capabilities: list[str],
    secret_ref: str | None = None,
    metadata_json: dict[str, Any] | None = None,
) -> BrokerConnection:
    code = broker_code.strip().lower()
    if code not in _SUPPORTED_BROKER_CODES:
        raise ValidationDomainError(
            f"Unsupported broker_code '{code}'. Allowed: {sorted(_SUPPORTED_BROKER_CODES)}."
        )
    assert_capabilities_read_only(capabilities)

    existing = (
        await db.execute(
            select(BrokerConnection).where(
                BrokerConnection.user_id == user_id,
                BrokerConnection.broker_code == code,
                BrokerConnection.label == label.strip(),
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError("A broker connection with this code and label already exists.")

    encrypted_ref = cipher.encrypt(secret_ref.strip()) if secret_ref and secret_ref.strip() else None
    conn = BrokerConnection(
        user_id=user_id,
        broker_code=code,
        label=label.strip(),
        access_mode="read_only",
        capabilities=sorted(set(capabilities)),
        secret_ref_encrypted=encrypted_ref,
        status="configured",
        metadata_json=metadata_json or {},
    )
    db.add(conn)
    await db.flush()
    await append_audit_event(
        db,
        event_type="broker_connection.created",
        actor_type="user",
        actor_id=user_id,
        resource_type="broker_connection",
        resource_id=str(conn.id),
        action_metadata={
            "broker_code": code,
            "access_mode": "read_only",
            "capabilities": conn.capabilities,
            "has_secret_ref": encrypted_ref is not None,
        },
    )
    return conn


async def list_broker_connections(db: AsyncSession, *, user_id: UUID) -> list[BrokerConnection]:
    stmt = (
        select(BrokerConnection)
        .where(BrokerConnection.user_id == user_id)
        .order_by(BrokerConnection.created_at.desc())
    )
    return list((await db.execute(stmt)).scalars().all())


async def delete_broker_connection(db: AsyncSession, *, user_id: UUID, connection_id: UUID) -> None:
    conn = (
        await db.execute(
            select(BrokerConnection).where(
                BrokerConnection.id == connection_id,
                BrokerConnection.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if conn is None:
        raise NotFoundError("Broker connection not found.")
    broker_code = conn.broker_code
    await db.delete(conn)
    await db.flush()
    await append_audit_event(
        db,
        event_type="broker_connection.deleted",
        actor_type="user",
        actor_id=user_id,
        resource_type="broker_connection",
        resource_id=str(connection_id),
        action_metadata={"broker_code": broker_code},
    )


async def list_data_providers(db: AsyncSession) -> list[DataProvider]:
    stmt = select(DataProvider).order_by(DataProvider.category.asc(), DataProvider.code.asc())
    return list((await db.execute(stmt)).scalars().all())


async def set_provider_enabled(
    db: AsyncSession,
    *,
    actor_id: UUID,
    code: str,
    is_enabled: bool,
) -> DataProvider:
    provider = (
        await db.execute(select(DataProvider).where(DataProvider.code == code))
    ).scalar_one_or_none()
    if provider is None:
        raise NotFoundError(f"Data provider '{code}' not found.")
    if is_enabled and provider.category == "paid":
        raise ForbiddenFinancialOperationError(
            "Paid providers are blocked by the initial zero-cost policy unless explicitly re-architected."
        )
    provider.is_enabled = is_enabled
    await db.flush()
    await append_audit_event(
        db,
        event_type="data_provider.toggled",
        actor_type="user",
        actor_id=actor_id,
        resource_type="data_provider",
        resource_id=provider.code,
        action_metadata={"is_enabled": is_enabled},
    )
    return provider


async def list_system_config(db: AsyncSession) -> list[SystemConfig]:
    return list((await db.execute(select(SystemConfig).order_by(SystemConfig.key.asc()))).scalars().all())


async def upsert_system_config(
    db: AsyncSession,
    cipher: SecretCipher,
    *,
    actor_id: UUID,
    key: str,
    value: str,
    is_secret: bool,
    description: str | None = None,
) -> SystemConfig:
    normalized_key = key.strip().lower()
    if normalized_key in _IMMUTABLE_CONFIG_KEYS and value != "recommendation_only":
        raise ForbiddenFinancialOperationError(
            "autonomy_mode is immutable and must remain 'recommendation_only'."
        )
    stored_value = cipher.encrypt(value) if is_secret else value
    row = (await db.execute(select(SystemConfig).where(SystemConfig.key == normalized_key))).scalar_one_or_none()
    if row is None:
        row = SystemConfig(
            key=normalized_key,
            value_text=stored_value,
            is_secret=is_secret,
            description=description,
        )
        db.add(row)
    else:
        row.value_text = stored_value
        row.is_secret = is_secret
        if description is not None:
            row.description = description
    await db.flush()
    await append_audit_event(
        db,
        event_type="system_config.upserted",
        actor_type="user",
        actor_id=actor_id,
        resource_type="system_config",
        resource_id=normalized_key,
        action_metadata={"is_secret": is_secret},
    )
    return row
