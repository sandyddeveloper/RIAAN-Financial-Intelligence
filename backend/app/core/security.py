"""Authentication, password hashing (Argon2id), token helpers, and read-only policy."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

from app.core.exceptions import AuthenticationError, ForbiddenFinancialOperationError

# Low-RAM Argon2id tuning (32 MiB, 2 iterations, 1 lane) — secure on CPU-only single-user hosts.
_PASSWORD_HASHER = PasswordHasher(time_cost=2, memory_cost=32768, parallelism=1)

# Canonical forbidden operation tokens (API paths, tool names, capability identifiers).
FORBIDDEN_OPERATION_TOKENS: tuple[str, ...] = (
    "place_order",
    "cancel_order",
    "modify_order",
    "order_place",
    "order_cancel",
    "buy_order",
    "sell_order",
    "execute_trade",
    "purchase_mf",
    "redeem_mf",
    "redeem",
    "create_sip",
    "modify_sip",
    "cancel_sip",
    "sip_mandate",
    "withdraw",
    "transfer_funds",
    "money_transfer",
    "initiate_payment",
    "modify_broker_account",
)

ALLOWED_READ_ONLY_CAPABILITIES: frozenset[str] = frozenset(
    {
        "holdings.read",
        "positions.read",
        "trade_history.read",
        "quotes.read",
        "history.read",
        "nav.read",
        "instruments.search",
        "cas.import_manual",
        "csv.import_manual",
    }
)


def hash_password(plain_password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    if len(plain_password) < 10:
        raise ValueError("Password must be at least 10 characters long.")
    return _PASSWORD_HASHER.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verify a plaintext password against an Argon2id hash."""
    try:
        return _PASSWORD_HASHER.verify(password_hash, plain_password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def needs_password_rehash(password_hash: str) -> bool:
    """Check if a stored Argon2id hash should be upgraded to current parameters."""
    try:
        return _PASSWORD_HASHER.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


def create_access_token(
    *,
    user_id: UUID,
    session_id: UUID,
    role: str,
    secret_key: str,
    algorithm: str = "HS256",
    expire_minutes: int = 15,
) -> tuple[str, datetime]:
    """Create a short-lived signed JWT access token bound to a DB session ID."""
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(minutes=expire_minutes)
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "sid": str(session_id),
        "role": role,
        "type": "access",
        "read_only": True,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
        "jti": secrets.token_hex(12),
    }
    token = jwt.encode(payload, secret_key, algorithm=algorithm)
    return token, expires_at


def decode_access_token(token: str, *, secret_key: str, algorithm: str = "HS256") -> dict[str, Any]:
    """Validate and decode a JWT access token."""
    try:
        payload = jwt.decode(token, secret_key, algorithms=[algorithm])
    except jwt.ExpiredSignatureError as exc:
        raise AuthenticationError("Access token has expired.") from exc
    except jwt.PyJWTError as exc:
        raise AuthenticationError("Invalid access token.") from exc

    if payload.get("type") != "access" or not payload.get("sub") or not payload.get("sid"):
        raise AuthenticationError("Invalid access token claims.")
    if payload.get("read_only") is not True:
        raise ForbiddenFinancialOperationError("Token violates read-only policy.")
    return payload


def generate_refresh_token() -> tuple[str, str]:
    """Return ``(raw_token, sha256_hex_hash)``. Only the hash is stored in PostgreSQL."""
    raw = secrets.token_urlsafe(48)
    return raw, hash_token(raw)


def hash_token(raw_token: str) -> str:
    """Return SHA-256 hex digest for storing opaque session/refresh tokens."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def assert_read_only_operation(operation_name: str) -> None:
    """Fail closed if any identifier attempts a forbidden financial action."""
    normalized = operation_name.strip().lower().replace("-", "_")
    for token in FORBIDDEN_OPERATION_TOKENS:
        if token in normalized:
            raise ForbiddenFinancialOperationError(
                f"Operation '{operation_name}' is prohibited by RIAAN's recommendation-only policy."
            )


def assert_capabilities_read_only(capabilities: list[str] | tuple[str, ...]) -> None:
    """Verify every declared broker/provider capability is strictly read-only."""
    for cap in capabilities:
        assert_read_only_operation(cap)
        if cap not in ALLOWED_READ_ONLY_CAPABILITIES:
            raise ForbiddenFinancialOperationError(
                f"Capability '{cap}' is not in the read-only allowlist."
            )


def normalize_host_header(host: str) -> str:
    """Strip port and trailing dot from an HTTP Host header."""
    value = host.strip().lower().rstrip(".")
    if not value:
        return ""
    if value.startswith("["):
        end = value.find("]")
        return value[: end + 1] if end != -1 else value
    if value.count(":") == 1:
        return value.rsplit(":", 1)[0]
    return value
