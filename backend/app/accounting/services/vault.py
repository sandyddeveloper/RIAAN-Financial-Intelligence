"""Fernet-encrypted local file vault with atomic writes and orphan cleanup."""

from __future__ import annotations

import os
import time
from pathlib import Path
from uuid import UUID, uuid4

from app.core.crypto import SecretCipher


class EncryptedFileVault:
    """Manages Fernet-encrypted statement files under ``<vault_dir>/<user_id>/<uuid>.enc``."""

    def __init__(self, vault_dir: str | Path) -> None:
        self._root = Path(vault_dir).resolve()

    @property
    def root(self) -> Path:
        return self._root

    def _ensure_dir(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self._root, 0o700)
            os.chmod(directory, 0o700)
        except OSError:
            # Windows ACLs may not support POSIX mode bits identically.
            pass

    def _resolve_safe_path(self, rel_path: str) -> Path:
        candidate = (self._root / rel_path).resolve()
        if self._root not in candidate.parents:
            raise ValueError("Vault path escapes configured vault directory.")
        return candidate

    def write_encrypted(
        self, *, user_id: UUID, plaintext_bytes: bytes, cipher: SecretCipher
    ) -> tuple[str, str]:
        """Encrypt ``plaintext_bytes`` in memory and write atomically to ``<user_id>/<uuid>.enc``.

        Returns ``(relative_path, encrypted_path_token)``.
        """
        if not plaintext_bytes:
            raise ValueError("Cannot store empty payload in encrypted vault.")
        user_dir = self._root / str(user_id)
        self._ensure_dir(user_dir)

        file_name = f"{uuid4()}.enc"
        rel_path = f"{user_id}/{file_name}"
        final_path = user_dir / file_name
        tmp_path = user_dir / f"{file_name}.tmp"

        ciphertext = cipher.encrypt_bytes(plaintext_bytes)
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(ciphertext)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, final_path)
            try:
                os.chmod(final_path, 0o600)
            except OSError:
                pass
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise

        encrypted_token = cipher.encrypt(rel_path)
        return rel_path, encrypted_token

    def read_decrypted(self, *, encrypted_path_token: str, cipher: SecretCipher) -> bytes:
        """Decrypt the stored vault path token and return decrypted file bytes."""
        rel_path = cipher.decrypt(encrypted_path_token)
        target = self._resolve_safe_path(rel_path)
        ciphertext = target.read_bytes()
        return cipher.decrypt_bytes(ciphertext)

    def delete_relative_path(self, rel_path: str) -> bool:
        """Delete a vault file by relative path if it exists within ``vault_dir``."""
        target = self._resolve_safe_path(rel_path)
        if target.exists() and target.is_file():
            target.unlink()
            return True
        return False

    def cleanup_orphans(
        self,
        *,
        user_id: UUID | None,
        referenced_rel_paths: set[str],
        min_tmp_age_seconds: float = 300.0,
    ) -> int:
        """Remove unreferenced ``.enc`` files and stale ``.enc.tmp`` files from the vault."""
        base = self._root / str(user_id) if user_id is not None else self._root
        if not base.exists():
            return 0
        now = time.time()
        removed = 0
        for item in base.rglob("*"):
            if not item.is_file():
                continue
            if item.name.endswith(".enc.tmp"):
                try:
                    age = now - item.stat().st_mtime
                except OSError:
                    continue
                if age < min_tmp_age_seconds:
                    continue
                try:
                    item.unlink()
                    removed += 1
                except OSError:
                    pass
                continue
            if not item.name.endswith(".enc"):
                continue
            rel = item.relative_to(self._root).as_posix()
            if rel not in referenced_rel_paths:
                try:
                    item.unlink()
                    removed += 1
                except OSError:
                    pass
        return removed
