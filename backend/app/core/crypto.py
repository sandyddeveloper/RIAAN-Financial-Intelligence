"""Symmetric encryption helper for secret references and encrypted system config.

Plaintext credentials are NEVER stored in PostgreSQL or emitted in API responses/logs.
"""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken


class SecretCipher:
    """Fernet authenticated-encryption wrapper (AES-128-CBC + HMAC-SHA256)."""

    def __init__(self, master_key: str) -> None:
        self._fernet = Fernet(master_key.strip().encode("utf-8"))

    def encrypt(self, plaintext: str) -> str:
        """Encrypt UTF-8 plaintext into a URL-safe base64 ciphertext string."""
        if not plaintext:
            raise ValueError("Cannot encrypt empty secret value.")
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: str) -> str:
        """Decrypt ciphertext produced with the same master key."""
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError("Failed to decrypt secret value (invalid token or wrong master key).") from exc


def mask_reference(secret_ref: str | None) -> str | None:
    """Mask a secret reference identifier for safe display."""
    if not secret_ref:
        return None
    if len(secret_ref) <= 4:
        return "****"
    return f"****{secret_ref[-4:]}"
