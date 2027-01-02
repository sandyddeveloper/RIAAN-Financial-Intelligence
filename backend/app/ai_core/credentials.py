"""BYOK LLM provider configuration and KeyringSecretCipher credential lifecycle (Stage B1)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher
from app.accounting.services.market_data_providers.errors import ProviderCredentialDecryptionError
from app.ai_core.errors import (
    LlmConfigurationError,
    LlmCredentialDecryptionError,
    LlmCredentialNotFoundError,
)
from app.ai_core.schemas import validate_configured_endpoint_url
from app.core.audit import append_audit_event
from app.db.models.ai_core import LlmProviderConfig

VALID_LLM_PROVIDERS = frozenset({"ollama", "gemini", "anthropic", "openai_compatible"})
CLOUD_LLM_PROVIDERS = frozenset({"gemini", "anthropic", "openai_compatible"})


@dataclass(frozen=True)
class LlmProviderConfigSummary:
    """Safe, non-secret summary of a user's LLM provider configuration."""

    id: UUID
    user_id: UUID
    provider_code: str
    config_name: str
    is_local: bool
    endpoint_url: str | None
    default_model: str
    cloud_egress_allowed: bool
    has_credential: bool
    credential_version: int
    encryption_key_version: int | None
    key_fingerprint: str | None
    is_active: bool
    rotated_at: datetime | None
    deactivated_at: datetime | None


def _to_summary(row: LlmProviderConfig) -> LlmProviderConfigSummary:
    return LlmProviderConfigSummary(
        id=row.id,
        user_id=row.user_id,
        provider_code=row.provider_code,
        config_name=row.config_name,
        is_local=row.is_local,
        endpoint_url=row.endpoint_url,
        default_model=row.default_model,
        cloud_egress_allowed=row.cloud_egress_allowed,
        has_credential=row.encrypted_api_key is not None,
        credential_version=row.credential_version,
        encryption_key_version=row.encryption_key_version,
        key_fingerprint=row.key_fingerprint,
        is_active=row.is_active,
        rotated_at=row.rotated_at,
        deactivated_at=row.deactivated_at,
    )


def _normalize_config_name(config_name: str) -> str:
    cleaned = config_name.strip()
    if not cleaned or len(cleaned) > 64:
        raise LlmConfigurationError("config_name must be between 1 and 64 characters.")
    return cleaned


def _normalize_model(default_model: str) -> str:
    cleaned = default_model.strip()
    if not cleaned or len(cleaned) > 120:
        raise LlmConfigurationError("default_model must be between 1 and 120 characters.")
    return cleaned


class LlmProviderConfigService:
    """Manages local Ollama configs and KeyringSecretCipher-encrypted BYOK cloud credentials."""

    def __init__(self, db: AsyncSession, keyring: KeyringSecretCipher) -> None:
        self._db = db
        self._keyring = keyring

    async def configure_ollama(
        self,
        *,
        user_id: UUID,
        default_model: str,
        endpoint_url: str | None = None,
        config_name: str = "default",
    ) -> LlmProviderConfigSummary:
        """Create or update a local-only Ollama configuration (zero cloud secret/egress)."""
        name = _normalize_config_name(config_name)
        model = _normalize_model(default_model)
        clean_endpoint = validate_configured_endpoint_url(
            provider_code="ollama", endpoint_url=endpoint_url
        )
        existing = (
            await self._db.execute(
                select(LlmProviderConfig).where(
                    LlmProviderConfig.user_id == user_id,
                    LlmProviderConfig.provider_code == "ollama",
                    LlmProviderConfig.config_name == name,
                )
            )
        ).scalar_one_or_none()

        if existing is None:
            row = LlmProviderConfig(
                user_id=user_id,
                provider_code="ollama",
                config_name=name,
                is_local=True,
                endpoint_url=clean_endpoint,
                default_model=model,
                cloud_egress_allowed=False,
                encrypted_api_key=None,
                encryption_key_version=None,
                credential_version=0,
                key_fingerprint=None,
                is_active=True,
            )
            self._db.add(row)
        else:
            existing.endpoint_url = clean_endpoint
            existing.default_model = model
            existing.cloud_egress_allowed = False
            existing.is_active = True
            existing.deactivated_at = None
            row = existing

        await self._db.flush()
        await append_audit_event(
            self._db,
            event_type="llm_ollama_configured",
            actor_type="user",
            actor_id=user_id,
            resource_type="llm_provider_config",
            resource_id=str(row.id),
            action_metadata={
                "provider_code": "ollama",
                "config_name": name,
                "default_model": model,
            },
        )
        await self._db.flush()
        return _to_summary(row)

    async def rotate_cloud_credential(
        self,
        *,
        user_id: UUID,
        provider_code: str,
        api_key: str,
        default_model: str,
        config_name: str = "default",
        endpoint_url: str | None = None,
        cloud_egress_allowed: bool | None = None,
    ) -> LlmProviderConfigSummary:
        """Create or rotate a cloud BYOK credential encrypted under KeyringSecretCipher."""
        code = provider_code.strip().lower()
        if code not in CLOUD_LLM_PROVIDERS:
            raise LlmConfigurationError(
                f"Cloud BYOK credentials are only valid for {sorted(CLOUD_LLM_PROVIDERS)}."
            )
        raw_key = api_key.strip()
        if len(raw_key) < 8:
            raise LlmConfigurationError("API key must be at least 8 non-whitespace characters.")
        if code == "openai_compatible" and not (endpoint_url and endpoint_url.strip()):
            raise LlmConfigurationError("openai_compatible requires an explicit endpoint_url.")
        clean_endpoint = validate_configured_endpoint_url(
            provider_code=code, endpoint_url=endpoint_url
        )

        name = _normalize_config_name(config_name)
        model = _normalize_model(default_model)
        ciphertext, key_ver = self._keyring.encrypt(raw_key)
        fingerprint = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:16]
        now = datetime.now(timezone.utc)

        existing = (
            await self._db.execute(
                select(LlmProviderConfig)
                .where(
                    LlmProviderConfig.user_id == user_id,
                    LlmProviderConfig.provider_code == code,
                    LlmProviderConfig.config_name == name,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()

        if existing is None:
            row = LlmProviderConfig(
                user_id=user_id,
                provider_code=code,
                config_name=name,
                is_local=False,
                endpoint_url=clean_endpoint,
                default_model=model,
                cloud_egress_allowed=bool(cloud_egress_allowed) if cloud_egress_allowed is not None else False,
                encrypted_api_key=ciphertext,
                encryption_key_version=key_ver,
                credential_version=1,
                key_fingerprint=fingerprint,
                is_active=True,
                rotated_at=now,
                deactivated_at=None,
            )
            self._db.add(row)
        else:
            existing.endpoint_url = clean_endpoint if clean_endpoint is not None else existing.endpoint_url
            existing.default_model = model
            if cloud_egress_allowed is not None:
                existing.cloud_egress_allowed = bool(cloud_egress_allowed)
            existing.encrypted_api_key = ciphertext
            existing.encryption_key_version = key_ver
            existing.credential_version = existing.credential_version + 1
            existing.key_fingerprint = fingerprint
            existing.is_active = True
            existing.rotated_at = now
            existing.deactivated_at = None
            row = existing

        await self._db.flush()
        await append_audit_event(
            self._db,
            event_type="llm_provider_credential_rotated",
            actor_type="user",
            actor_id=user_id,
            resource_type="llm_provider_config",
            resource_id=str(row.id),
            action_metadata={
                "provider_code": code,
                "config_name": name,
                "credential_version": row.credential_version,
                "encryption_key_version": key_ver,
                "key_fingerprint": fingerprint,
                "cloud_egress_allowed": row.cloud_egress_allowed,
            },
        )
        await self._db.flush()
        return _to_summary(row)

    async def deactivate_cloud_credential(
        self,
        *,
        user_id: UUID,
        provider_code: str,
        config_name: str = "default",
    ) -> LlmProviderConfigSummary:
        """Deactivate and scrub ciphertext for a user's cloud BYOK credential."""
        code = provider_code.strip().lower()
        name = _normalize_config_name(config_name)
        row = (
            await self._db.execute(
                select(LlmProviderConfig)
                .where(
                    LlmProviderConfig.user_id == user_id,
                    LlmProviderConfig.provider_code == code,
                    LlmProviderConfig.config_name == name,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise LlmCredentialNotFoundError("LLM provider configuration not found.")
        if row.is_local:
            raise LlmConfigurationError("Ollama local configuration does not hold cloud credentials.")

        now = datetime.now(timezone.utc)
        row.encrypted_api_key = None
        row.encryption_key_version = None
        row.key_fingerprint = None
        row.cloud_egress_allowed = False
        row.is_active = False
        row.deactivated_at = now
        await self._db.flush()

        await append_audit_event(
            self._db,
            event_type="llm_provider_credential_deactivated",
            actor_type="user",
            actor_id=user_id,
            resource_type="llm_provider_config",
            resource_id=str(row.id),
            action_metadata={
                "provider_code": code,
                "config_name": name,
                "credential_version": row.credential_version,
            },
        )
        await self._db.flush()
        return _to_summary(row)

    async def resolve_cloud_api_key(
        self,
        *,
        user_id: UUID,
        provider_code: str,
        config_name: str = "default",
    ) -> str:
        """Decrypt an active cloud BYOK API key, failing closed if key_version is unavailable."""
        code = provider_code.strip().lower()
        name = _normalize_config_name(config_name)
        row = (
            await self._db.execute(
                select(LlmProviderConfig).where(
                    LlmProviderConfig.user_id == user_id,
                    LlmProviderConfig.provider_code == code,
                    LlmProviderConfig.config_name == name,
                )
            )
        ).scalar_one_or_none()
        if (
            row is None
            or not row.is_active
            or row.is_local
            or row.encrypted_api_key is None
            or row.encryption_key_version is None
        ):
            raise LlmCredentialNotFoundError(
                f"Active cloud BYOK credential not found for {code!r} ({name!r})."
            )
        try:
            return self._keyring.decrypt(
                row.encrypted_api_key, key_version=row.encryption_key_version
            )
        except ProviderCredentialDecryptionError as exc:
            raise LlmCredentialDecryptionError(str(exc)) from exc

    async def list_configs(self, *, user_id: UUID) -> list[LlmProviderConfigSummary]:
        """List all LLM provider configurations owned by the given user (never exposing secrets)."""
        rows = (
            await self._db.execute(
                select(LlmProviderConfig)
                .where(LlmProviderConfig.user_id == user_id)
                .order_by(LlmProviderConfig.provider_code.asc(), LlmProviderConfig.config_name.asc())
            )
        ).scalars().all()
        return [_to_summary(row) for row in rows]
