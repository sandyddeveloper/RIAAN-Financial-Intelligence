"""Unit tests for Fernet encryption helper and sliding-window rate limiter."""

from __future__ import annotations

import pytest
from app.core.crypto import SecretCipher, mask_reference
from app.core.rate_limit import SlidingWindowRateLimiter
from cryptography.fernet import Fernet

pytestmark = pytest.mark.unit


def test_cipher_roundtrip_and_wrong_key_failure() -> None:
    key1 = Fernet.generate_key().decode("utf-8")
    key2 = Fernet.generate_key().decode("utf-8")
    c1 = SecretCipher(key1)
    c2 = SecretCipher(key2)

    ct = c1.encrypt("keyring://groww/profile-1")
    assert ct != "keyring://groww/profile-1"
    assert c1.decrypt(ct) == "keyring://groww/profile-1"

    with pytest.raises(ValueError, match="decrypt"):
        c2.decrypt(ct)


def test_cipher_rejects_empty_secret() -> None:
    c = SecretCipher(Fernet.generate_key().decode("utf-8"))
    with pytest.raises(ValueError, match="empty"):
        c.encrypt("")


def test_mask_reference() -> None:
    assert mask_reference(None) is None
    assert mask_reference("abc") == "****"
    assert mask_reference("keyring://groww/slot1234") == "****1234"


def test_rate_limiter_enforces_limit_and_isolates_buckets() -> None:
    rl = SlidingWindowRateLimiter()
    assert rl.allow("ip1", limit=2, window_seconds=60) == (True, 1)
    assert rl.allow("ip1", limit=2, window_seconds=60) == (True, 0)
    assert rl.allow("ip1", limit=2, window_seconds=60) == (False, 0)
    # Different bucket still allowed
    assert rl.allow("ip2", limit=2, window_seconds=60) == (True, 1)
    rl.reset()
    assert rl.allow("ip1", limit=2, window_seconds=60) == (True, 1)
