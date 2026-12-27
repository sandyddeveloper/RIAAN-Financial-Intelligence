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


def _valid_prod_overrides(**extra) -> dict:
    base = {
        "env": "production",
        "jwt_secret_key": "prod-jwt-key-" + "z" * 40,
        "database_url": "postgresql+asyncpg://riaan_app:StrongUniqueDbPwd99!@127.0.0.1:5432/riaan_wealth",
        "cookie_secure": True,
        "cookie_samesite": "strict",
        "allowed_hosts": "localhost,127.0.0.1",
        "cors_origins": "",
        "rate_limit_enabled": True,
        "db_echo": False,
        "log_level": "INFO",
    }
    base.update(extra)
    return base


def test_production_rejects_placeholder_secrets() -> None:
    with pytest.raises(ValidationError, match="placeholder"):
        make_test_settings(
            **_valid_prod_overrides(
                jwt_secret_key="CHANGE_ME_super_secret_placeholder_key_1234567890",
            )
        )


def test_production_rejects_placeholder_db_password() -> None:
    with pytest.raises(ValidationError, match="placeholder"):
        make_test_settings(
            **_valid_prod_overrides(
                database_url="postgresql+asyncpg://riaan:change_me_long_pw@127.0.0.1:5432/riaan_wealth",
            )
        )


def test_omitted_env_fails_closed_to_production_defaults() -> None:
    from app.config.settings import Settings
    from tests.conftest import TEST_FERNET_KEY

    s = Settings(
        jwt_secret_key="x" * 48,
        encryption_master_key=TEST_FERNET_KEY,
        database_url="postgresql+asyncpg://riaan_app:StrongUniqueDbPwd99!@127.0.0.1:5432/riaan_wealth",
        _env_file=None,
    )
    assert s.env == "production"
    assert s.cookie_secure is True
    assert s.cookie_samesite == "strict"
    assert s.cors_origins_list == []
    assert "testserver" not in s.allowed_hosts_list
    assert s.rate_limit_enabled is True
    assert s.db_echo is False


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"cookie_secure": False}, "cookie_secure=True"),
        ({"cookie_samesite": "lax"}, "cookie_samesite='strict'"),
        ({"rate_limit_enabled": False}, "rate_limit_enabled=True"),
        ({"db_echo": True}, "db_echo=True"),
        ({"log_level": "DEBUG"}, "DEBUG"),
        ({"allowed_hosts": "localhost,testserver"}, "testserver"),
        ({"allowed_hosts": "*"}, "Wildcard"),
        ({"cors_origins": "http://localhost:5173"}, "https://"),
        (
            {"database_url": "postgresql+asyncpg://riaan_app:short@127.0.0.1:5432/riaan_wealth"},
            "at least 12 characters",
        ),
        (
            {"database_url": "postgresql+asyncpg://riaan_app:riaan_local_dev_pw@127.0.0.1:5432/riaan_wealth"},
            "placeholder",
        ),
    ],
)
def test_production_rejects_weakened_security_settings(overrides: dict, match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        make_test_settings(**_valid_prod_overrides(**overrides))


def test_cookie_runtime_guard_fails_closed_if_mutated_in_production() -> None:
    from app.api.v1.auth import _cookie_security_params

    s = make_test_settings(**_valid_prod_overrides())
    assert _cookie_security_params(s) == (True, "strict")
    # Simulate post-init tampering
    s.cookie_secure = False
    with pytest.raises(RuntimeError, match="Insecure cookie"):
        _cookie_security_params(s)


def test_cors_middleware_omitted_when_no_origins_configured() -> None:
    from app.main import create_app
    from starlette.middleware.cors import CORSMiddleware

    app = create_app(make_test_settings(cors_origins=""))
    assert all(m.cls is not CORSMiddleware for m in app.user_middleware)

