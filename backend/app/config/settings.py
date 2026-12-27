"""Application configuration powered by Pydantic Settings."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from cryptography.fernet import Fernet
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_PLACEHOLDER_MARKERS = ("CHANGE_ME", "EXAMPLE", "REPLACE_ME", "TODO")


def _parse_csv(raw: str | list[str]) -> list[str]:
    if isinstance(raw, list):
        return [item.strip() for item in raw if item.strip()]
    return [item.strip() for item in raw.split(",") if item.strip()]


class Settings(BaseSettings):
    """Typed, validated configuration for RIAAN Wealth backend."""

    model_config = SettingsConfigDict(
        env_prefix="RIAAN_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Application
    env: Literal["development", "testing", "production"] = "development"
    app_name: str = "RIAAN Wealth"
    app_version: str = "0.2.0"
    api_prefix: str = "/api/v1"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_json: bool = True

    # Recommendation-only invariant — cannot be turned off.
    read_only_mode: bool = True

    # Security & tokens
    jwt_secret_key: SecretStr = Field(min_length=32)
    jwt_algorithm: Literal["HS256"] = "HS256"
    encryption_master_key: SecretStr
    access_token_expire_minutes: int = Field(default=15, ge=1, le=60)
    refresh_token_expire_days: int = Field(default=7, ge=1, le=30)
    cookie_secure: bool = False
    refresh_cookie_name: str = "riaan_refresh_token"

    allowed_hosts: str = "localhost,127.0.0.1,::1,testserver"
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # Rate limiting (in-memory, zero external dependency)
    rate_limit_enabled: bool = True
    auth_rate_limit_per_minute: int = Field(default=10, ge=1, le=600)
    api_rate_limit_per_minute: int = Field(default=120, ge=1, le=6000)

    # PostgreSQL 16 (lean pool tuned for single-user local host)
    database_url: str
    db_pool_size: int = Field(default=2, ge=1, le=10)
    db_max_overflow: int = Field(default=3, ge=0, le=10)
    db_pool_timeout_seconds: int = Field(default=10, ge=1, le=60)
    db_pool_recycle_seconds: int = Field(default=1800, ge=60, le=7200)
    db_echo: bool = False

    # Redis — strictly optional and disabled by default.
    redis_enabled: bool = False
    redis_url: str = "redis://127.0.0.1:6379/0"

    @field_validator("api_prefix")
    @classmethod
    def _validate_api_prefix(cls, value: str) -> str:
        normalized = value.strip().rstrip("/")
        if not normalized.startswith("/"):
            raise ValueError("api_prefix must start with '/'")
        return normalized

    @field_validator("read_only_mode")
    @classmethod
    def _enforce_read_only(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("RIAAN Wealth is strictly recommendation-only; read_only_mode must be True.")
        return value

    @field_validator("encryption_master_key")
    @classmethod
    def _validate_fernet_key(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value().strip().encode("utf-8")
        try:
            Fernet(raw)
        except Exception as exc:
            raise ValueError("encryption_master_key must be a valid URL-safe base64 32-byte Fernet key.") from exc
        return value

    @field_validator("database_url")
    @classmethod
    def _validate_database_url(cls, value: str) -> str:
        if not value.startswith("postgresql+asyncpg://"):
            raise ValueError("database_url must use the 'postgresql+asyncpg://' driver scheme.")
        return value

    @property
    def allowed_hosts_list(self) -> list[str]:
        return [h.lower().rstrip(".") for h in _parse_csv(self.allowed_hosts)]

    @property
    def cors_origins_list(self) -> list[str]:
        origins = _parse_csv(self.cors_origins)
        if "*" in origins:
            raise ValueError("Wildcard '*' is forbidden in cors_origins while credentials are enabled.")
        return origins

    @model_validator(mode="after")
    def _validate_security_invariants(self) -> Settings:
        # Always validate CORS origins eagerly so startup fails closed.
        _ = self.cors_origins_list
        if not self.allowed_hosts_list:
            raise ValueError("allowed_hosts must contain at least one explicit hostname.")
        if self.redis_enabled and not self.redis_url.startswith(("redis://", "rediss://")):
            raise ValueError("redis_url must use redis:// or rediss:// when redis_enabled is True.")
        if self.env == "production":
            jwt_val = self.jwt_secret_key.get_secret_value()
            if any(marker in jwt_val.upper() for marker in _PLACEHOLDER_MARKERS):
                raise ValueError("Production requires a real RIAAN_JWT_SECRET_KEY (placeholder detected).")
            if "change_me" in self.database_url.lower():
                raise ValueError("Production requires a real database password (placeholder detected).")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance (call cache_clear() in tests when overriding env)."""
    return Settings()
