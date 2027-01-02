"""Application configuration powered by Pydantic Settings."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.fernet import Fernet
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_PLACEHOLDER_MARKERS = (
    "CHANGE_ME",
    "CHANGEME",
    "EXAMPLE",
    "REPLACE_ME",
    "TODO",
    "LOCAL_DEV",
    "DEFAULT_SECRET",
    "YOUR_",
)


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

    # Application — fail closed to production when RIAAN_ENV is omitted.
    env: Literal["development", "testing", "production"] = "production"
    app_name: str = "RIAAN Wealth"
    app_version: str = "0.2.1"
    api_prefix: str = "/api/v1"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_json: bool = True

    # Recommendation-only invariant — cannot be turned off.
    read_only_mode: bool = True

    # Security & tokens
    jwt_secret_key: SecretStr = Field(min_length=32)
    jwt_algorithm: Literal["HS256"] = "HS256"
    encryption_master_key: SecretStr
    provider_keyring_keys_json: SecretStr | None = None
    provider_keyring_primary_version: int = Field(default=1, ge=1)
    access_token_expire_minutes: int = Field(default=15, ge=1, le=60)
    refresh_token_expire_days: int = Field(default=7, ge=1, le=30)
    cookie_secure: bool = True
    cookie_samesite: Literal["strict", "lax"] = "strict"
    refresh_cookie_name: str = "riaan_refresh_token"

    allowed_hosts: str = "localhost,127.0.0.1,::1"
    # Desktop & mobile clients do not need browser CORS; keep empty unless explicitly opted in.
    cors_origins: str = ""

    # Rate limiting (in-memory, zero external dependency)
    rate_limit_enabled: bool = True
    auth_rate_limit_per_minute: int = Field(default=10, ge=1, le=600)
    api_rate_limit_per_minute: int = Field(default=120, ge=1, le=6000)

    # PostgreSQL 18 (lean pool tuned for single-user local host)
    database_url: str
    db_pool_size: int = Field(default=2, ge=1, le=10)
    db_max_overflow: int = Field(default=3, ge=0, le=10)
    db_pool_timeout_seconds: int = Field(default=10, ge=1, le=60)
    db_pool_recycle_seconds: int = Field(default=1800, ge=60, le=7200)
    db_echo: bool = False

    # Redis — strictly optional and disabled by default.
    redis_enabled: bool = False
    redis_url: str = "redis://127.0.0.1:6379/0"

    # Encrypted local vault for imported financial statements
    vault_dir: str = "./data/vault"
    max_import_bytes: int = Field(default=20 * 1024 * 1024, ge=1024, le=100 * 1024 * 1024)

    # Local Apache Parquet market-data archive store
    parquet_dir: str = "./data/parquet"
    parquet_compression: Literal["zstd", "snappy", "none"] = "zstd"
    max_parquet_export_rows: int = Field(default=250_000, ge=1, le=5_000_000)
    max_parquet_file_bytes: int = Field(
        default=100 * 1024 * 1024, ge=1024, le=1024 * 1024 * 1024
    )

    # Phase B: RIAAN Core AI (Ollama zero-egress default + gated BYOK cloud)
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_allow_non_loopback: bool = False
    vda_authorized_verifier_ids: str = ""
    vda_trusted_issuer_hmac_keys_json: SecretStr = SecretStr("{}")
    ollama_default_model: str = "qwen2.5:7b-instruct"
    ollama_timeout_seconds: int = Field(default=60, ge=5, le=600)
    ollama_max_concurrency: int = Field(default=1, ge=1, le=1)
    cloud_llm_egress_enabled: bool = False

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

    @property
    def vda_authorized_verifier_uuids(self) -> frozenset[UUID]:
        out: set[UUID] = set()
        for item in _parse_csv(self.vda_authorized_verifier_ids):
            try:
                out.add(UUID(item))
            except ValueError as exc:
                raise ValueError(
                    f"Invalid UUID in vda_authorized_verifier_ids: {item!r}"
                ) from exc
        return frozenset(out)

    @property
    def vda_trusted_issuer_hmac_keys(self) -> dict[str, bytes]:
        """Server-configured trusted VDA issuer HMAC-SHA256 keys keyed by issuer_id."""
        import json

        raw = self.vda_trusted_issuer_hmac_keys_json.get_secret_value().strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise ValueError("vda_trusted_issuer_hmac_keys_json must be valid JSON.") from exc
        if not isinstance(parsed, dict):
            raise ValueError("vda_trusted_issuer_hmac_keys_json must be a JSON object.")
        out: dict[str, bytes] = {}
        for k, v in parsed.items():
            issuer_id = str(k).strip()
            secret = str(v).strip()
            if not issuer_id or len(secret) < 16:
                raise ValueError(
                    "Each entry in vda_trusted_issuer_hmac_keys_json must map a non-empty issuer_id to a secret >= 16 chars."
                )
            out[issuer_id] = secret.encode("utf-8")
        return out

    @model_validator(mode="after")
    def _validate_security_invariants(self) -> Settings:
        # Always validate CORS origins eagerly so startup fails closed.
        cors_origins = self.cors_origins_list
        allowed_hosts = self.allowed_hosts_list
        if not allowed_hosts:
            raise ValueError("allowed_hosts must contain at least one explicit hostname.")
        if "*" in allowed_hosts:
            raise ValueError("Wildcard '*' is forbidden in allowed_hosts.")
        if self.redis_enabled and not self.redis_url.startswith(("redis://", "rediss://")):
            raise ValueError("redis_url must use redis:// or rediss:// when redis_enabled is True.")
        parsed_ollama = urlsplit(self.ollama_base_url.strip())
        if parsed_ollama.scheme not in ("http", "https") or not parsed_ollama.hostname:
            raise ValueError("ollama_base_url must be a valid http:// or https:// URL.")
        ollama_host = parsed_ollama.hostname.lower()
        if not self.ollama_allow_non_loopback and ollama_host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError(
                "ollama_base_url must target a loopback host unless ollama_allow_non_loopback=True."
            )
        if self.env == "production":
            if self.cookie_secure is not True:
                raise ValueError("Production requires cookie_secure=True for authentication cookies.")
            if self.cookie_samesite != "strict":
                raise ValueError("Production requires cookie_samesite='strict' for authentication cookies.")
            if self.rate_limit_enabled is not True:
                raise ValueError("Production requires rate_limit_enabled=True.")
            if self.db_echo is True:
                raise ValueError("Production forbids db_echo=True to prevent query/parameter leakage.")
            if self.log_level == "DEBUG":
                raise ValueError("Production forbids log_level='DEBUG'.")
            if "testserver" in allowed_hosts:
                raise ValueError("Production forbids 'testserver' in allowed_hosts.")
            for origin in cors_origins:
                if not origin.startswith("https://"):
                    raise ValueError("Production CORS origins must use 'https://'.")
            jwt_val = self.jwt_secret_key.get_secret_value()
            if any(marker in jwt_val.upper() for marker in _PLACEHOLDER_MARKERS):
                raise ValueError("Production requires a real RIAAN_JWT_SECRET_KEY (placeholder detected).")
            parsed_db = urlsplit(self.database_url)
            db_password = parsed_db.password or ""
            if len(db_password) < 12:
                raise ValueError("Production requires a database password of at least 12 characters.")
            if any(marker in db_password.upper() for marker in _PLACEHOLDER_MARKERS):
                raise ValueError("Production requires a real database password (placeholder detected).")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance (call cache_clear() in tests when overriding env)."""
    return Settings()
