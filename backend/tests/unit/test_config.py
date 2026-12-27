"""Unit tests for Pydantic Settings validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from tests.conftest import make_test_settings

pytestmark = pytest.mark.unit


def test_default_settings_safe_and_redis_disabled() -> None:
    s = make_test_settings()
    assert s.read_only_mode is True
    assert s.redis_enabled is False
    assert s.db_pool_size == 2
    assert s.db_max_overflow == 2


def test_rejects_disabling_read_only_mode() -> None:
    with pytest.raises(ValidationError, match="read_only_mode"):
        make_test_settings(read_only_mode=False)


def test_rejects_wildcard_cors_origin() -> None:
    with pytest.raises(ValidationError, match="Wildcard"):
        make_test_settings(cors_origins="*")


def test_rejects_non_asyncpg_database_url() -> None:
    with pytest.raises(ValidationError, match="postgresql\\+asyncpg://"):
        make_test_settings(database_url="sqlite:///local.db")


def test_rejects_invalid_fernet_key() -> None:
    with pytest.raises(ValidationError, match="Fernet"):
        make_test_settings(encryption_master_key="not-a-valid-key")


def test_rejects_short_jwt_secret() -> None:
    with pytest.raises(ValidationError):
        make_test_settings(jwt_secret_key="short")


def test_production_rejects_placeholder_secrets() -> None:
    with pytest.raises(ValidationError, match="placeholder"):
        make_test_settings(
            env="production",
            jwt_secret_key="CHANGE_ME_super_secret_placeholder_key_1234567890",
        )


def test_production_rejects_placeholder_db_password() -> None:
    with pytest.raises(ValidationError, match="placeholder"):
        make_test_settings(
            env="production",
            database_url="postgresql+asyncpg://riaan:change_me@127.0.0.1:5432/riaan_wealth",
        )
