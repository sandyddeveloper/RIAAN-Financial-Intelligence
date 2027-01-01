"""Keyring-backed SecretCipher and ownership-aware provider credential resolver."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.accounting.services.market_data_providers.errors import (
    ProviderAuthError,
    ProviderCredentialDecryptionError,
)
from app.core.crypto import SecretCipher
from app.db.models.accounting import MarketDataProviderCredential
from app.db.models.connections import DataProvider


class KeyringSecretCipher:
    """Versioned Fernet keyring supporting primary + retired encryption keys."""

    def __init__(self, keys_by_version: dict[int, str], *, primary_version: int) -> None:
        if primary_version not in keys_by_version:
            raise ValueError("primary_version must exist in keys_by_version.")
        self._primary_version = primary_version
        self._ciphers: dict[int, SecretCipher] = {
            ver: SecretCipher(key) for ver, key in keys_by_version.items()
        }

    @property
    def primary_version(self) -> int:
        return self._primary_version

    def encrypt(self, plaintext: str) -> tuple[str, int]:
        """Encrypt plaintext with the primary key, returning (ciphertext, encryption_key_version)."""
        return self._ciphers[self._primary_version].encrypt(plaintext), self._primary_version

    def decrypt(self, ciphertext: str, *, key_version: int) -> str:
        """Decrypt ciphertext using the specified encryption_key_version."""
        cipher = self._ciphers.get(key_version)
        if cipher is None:
            raise ProviderCredentialDecryptionError(
                f"Encryption key version {key_version} is not configured."
            )
        try:
            return cipher.decrypt(ciphertext)
        except ValueError as exc:
            raise ProviderCredentialDecryptionError(
                f"Failed to decrypt credential with key_version={key_version}."
            ) from exc


@dataclass(frozen=True)
class ResolvedProviderCredential:
    """In-memory resolved credential (never serialized to logs, DTOs, or API responses)."""

    credential_id: UUID | None
    scope_type: str
    credential_version: int | None
    api_key: str | None


class ProviderCredentialResolver:
    """Resolves user BYOK or system-managed credentials for a DataProvider."""

    def __init__(
        self,
        db: AsyncSession,
        keyring: KeyringSecretCipher,
        *,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> None:
        self._db = db
        self._keyring = keyring
        self._session_factory = session_factory

    async def resolve_for_provider(
        self, *, provider: DataProvider, user_id: UUID
    ) -> ResolvedProviderCredential:
        if not provider.requires_auth:
            return ResolvedProviderCredential(
                credential_id=None,
                scope_type="none",
                credential_version=None,
                api_key=None,
            )

        # Prefer active user BYOK credential first, then active system credential.
        user_cred = (
            await self._db.execute(
                select(MarketDataProviderCredential).where(
                    MarketDataProviderCredential.provider_id == provider.id,
                    MarketDataProviderCredential.scope_type == "user",
                    MarketDataProviderCredential.user_id == user_id,
                    MarketDataProviderCredential.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()

        cred = user_cred
        if cred is None:
            cred = (
                await self._db.execute(
                    select(MarketDataProviderCredential).where(
                        MarketDataProviderCredential.provider_id == provider.id,
                        MarketDataProviderCredential.scope_type == "system",
                        MarketDataProviderCredential.is_active.is_(True),
                    )
                )
            ).scalar_one_or_none()

        if cred is None:
            raise ProviderAuthError(
                f"No active credential configured for provider {provider.code!r}."
            )

        if cred.auth_status == "invalid":
            raise ProviderAuthError(
                f"Credential for provider {provider.code!r} is marked invalid; rotation required."
            )

        try:
            plaintext = self._keyring.decrypt(
                cred.encrypted_secret, key_version=cred.encryption_key_version
            )
        except ProviderCredentialDecryptionError:
            if self._session_factory is not None:
                async with self._session_factory() as err_db:
                    async with err_db.begin():
                        await err_db.execute(
                            update(MarketDataProviderCredential)
                            .where(MarketDataProviderCredential.id == cred.id)
                            .values(auth_status="invalid")
                        )
            else:
                cred.auth_status = "invalid"
                await self._db.flush()
            raise

        return ResolvedProviderCredential(
            credential_id=cred.id,
            scope_type=cred.scope_type,
            credential_version=cred.credential_version,
            api_key=plaintext,
        )
