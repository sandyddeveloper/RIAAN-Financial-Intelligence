"""Unit tests for Argon2id, JWT tokens, opaque refresh tokens, and Host normalization."""

from __future__ import annotations

from uuid import uuid4

import pytest
from app.core.exceptions import AuthenticationError, ForbiddenFinancialOperationError
from app.core.security import (
    create_access_token,
    decode_access_token,
    generate_refresh_token,
    hash_password,
    hash_token,
    normalize_host_header,
    verify_password,
)

pytestmark = pytest.mark.unit


def test_argon2id_hash_and_verify() -> None:
    pw = "StrongWealthPass!2026"
    digest = hash_password(pw)
    assert digest.startswith("$argon2id$")
    assert verify_password(pw, digest) is True
    assert verify_password("WrongPassword!2026", digest) is False


def test_hash_password_enforces_min_length() -> None:
    with pytest.raises(ValueError, match="at least 10"):
        hash_password("short123")


def test_access_token_roundtrip_and_tamper_rejection() -> None:
    uid = uuid4()
    sid = uuid4()
    secret = "unit-test-secret-key-with-plenty-of-length-1234"
    token, _exp = create_access_token(user_id=uid, session_id=sid, role="owner", secret_key=secret)
    decoded = decode_access_token(token, secret_key=secret)
    assert decoded["sub"] == str(uid)
    assert decoded["sid"] == str(sid)
    assert decoded["read_only"] is True

    with pytest.raises(AuthenticationError):
        decode_access_token(token, secret_key="different-secret-key-with-plenty-of-length-999")


def test_access_token_rejects_expired_token() -> None:
    secret = "unit-test-secret-key-with-plenty-of-length-1234"
    token, _exp = create_access_token(
        user_id=uuid4(),
        session_id=uuid4(),
        role="owner",
        secret_key=secret,
        expire_minutes=-1,
    )
    with pytest.raises(AuthenticationError, match="expired"):
        decode_access_token(token, secret_key=secret)


def test_access_token_rejects_non_readonly_claim() -> None:
    import jwt

    secret = "unit-test-secret-key-with-plenty-of-length-1234"
    forged = jwt.encode(
        {
            "sub": str(uuid4()),
            "sid": str(uuid4()),
            "type": "access",
            "read_only": False,
        },
        secret,
        algorithm="HS256",
    )
    with pytest.raises(ForbiddenFinancialOperationError):
        decode_access_token(forged, secret_key=secret)


def test_refresh_token_hash_is_deterministic_sha256() -> None:
    raw, digest = generate_refresh_token()
    assert len(raw) >= 40
    assert len(digest) == 64
    assert hash_token(raw) == digest


def test_normalize_host_header() -> None:
    assert normalize_host_header("localhost:8000") == "localhost"
    assert normalize_host_header("127.0.0.1:5173.") == "127.0.0.1"
    assert normalize_host_header("[::1]:8000") == "[::1]"
