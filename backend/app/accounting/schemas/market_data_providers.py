"""Validated capability, credential, sync, and read-model schemas for market data providers (Phase A2.1 & A2.4)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.accounting.schemas.common import StrictRequestModel


class ProviderCapabilities(BaseModel):
    """Strict, validated provider capability declaration stored in capabilities_json."""

    model_config = ConfigDict(extra="forbid")

    supports_prices: bool = False
    supports_fx: bool = False
    supports_historical_backfill: bool = False
    supported_asset_groups: list[
        Literal["equity", "mutual_fund", "etf", "bond", "crypto", "commodity", "cash"]
    ] = Field(default_factory=list)
    supported_intervals: list[Literal["1D", "1H", "SPOT", "NAV"]] = Field(default_factory=list)
    supported_price_types: list[Literal["EOD_CLOSE", "NAV", "SPOT", "DELAYED", "MANUAL"]] = Field(
        default_factory=list
    )
    max_batch_symbols: int = Field(default=100, ge=1, le=500)
    max_lookback_days: int = Field(default=366, ge=1, le=3650)


_VALID_ID_TYPES = frozenset(
    {
        "isin",
        "amfi_code",
        "nse_symbol",
        "bse_scrip",
        "yahoo_ticker",
        "cusip",
        "figi",
        "coingecko_id",
        "rta_code",
        "groww_symbol",
        "other",
    }
)


class RotateProviderCredentialRequest(StrictRequestModel):
    api_key: str = Field(min_length=4, max_length=512)

    @model_validator(mode="after")
    def _strip_and_check_non_empty(self) -> RotateProviderCredentialRequest:
        cleaned = self.api_key.strip()
        if len(cleaned) < 4:
            raise ValueError("api_key must contain at least 4 non-whitespace characters.")
        self.api_key = cleaned
        return self


class CredentialRotationOutput(BaseModel):
    provider_code: str
    scope_type: Literal["user"] = "user"
    credential_version: int
    auth_status: Literal["valid", "invalid", "rotated"]
    rotated_at: datetime


class MarketDataProviderHealthOutput(BaseModel):
    code: str
    name: str
    category: str
    requires_auth: bool
    is_enabled: bool
    rate_limit_rpm: int
    circuit_state: Literal["closed", "open", "half_open"]
    cooldown_until: datetime | None
    consecutive_failures: int
    last_success_at: datetime | None
    last_failure_at: datetime | None
    capabilities: ProviderCapabilities
    user_credential_status: Literal["none", "valid", "invalid"]
    system_credential_status: Literal["none", "valid", "invalid"] | None = None
    effective_auth_state: (
        Literal[
            "not_required",
            "user_byok",
            "system_fallback",
            "blocked_invalid_user_cred",
            "missing",
        ]
        | None
    ) = None


class SyncProviderRequest(StrictRequestModel):
    run_type: Literal["PRICES", "FX_RATES"]
    instrument_ids: list[UUID] = Field(default_factory=list, max_length=500)
    preferred_id_types: list[str] = Field(default_factory=lambda: ["nse_symbol", "isin"])
    fx_pairs: list[tuple[str, str]] = Field(default_factory=list, max_length=500)
    from_date: date
    to_date: date
    fail_fast: bool = False

    @model_validator(mode="after")
    def _validate_sync_matrix(self) -> SyncProviderRequest:
        if self.from_date > self.to_date:
            raise ValueError("from_date must not be after to_date.")
        if self.run_type == "PRICES":
            if not self.instrument_ids:
                raise ValueError("PRICES sync requires at least one instrument_id.")
            if self.fx_pairs:
                raise ValueError("PRICES sync must not include fx_pairs.")
            if not self.preferred_id_types:
                raise ValueError("PRICES sync requires at least one preferred_id_type.")
            norm_types: list[str] = []
            for t in self.preferred_id_types:
                nt = t.strip().lower()
                if nt not in _VALID_ID_TYPES:
                    raise ValueError(f"Unsupported identifier id_type: {t!r}.")
                norm_types.append(nt)
            self.preferred_id_types = norm_types
        else:
            if not self.fx_pairs:
                raise ValueError("FX_RATES sync requires at least one fx_pair.")
            if self.instrument_ids:
                raise ValueError("FX_RATES sync must not include instrument_ids.")
            norm_pairs: list[tuple[str, str]] = []
            for base, quote in self.fx_pairs:
                b, q = base.strip().upper(), quote.strip().upper()
                if len(b) != 3 or not b.isalpha() or len(q) != 3 or not q.isalpha():
                    raise ValueError(f"Invalid ISO-4217 FX pair: ({base!r}, {quote!r}).")
                norm_pairs.append((b, q))
            self.fx_pairs = norm_pairs
        return self


class SyncRunOutput(BaseModel):
    sync_run_id: UUID
    provider_code: str
    run_type: str
    status: str
    requested_count: int
    ingested_count: int
    skipped_count: int
    error_count: int
    from_date: date | None = None
    to_date: date | None = None
    sanitized_params_json: dict[str, Any] = Field(default_factory=dict)
    idempotent_replay: bool = False
    failure_category: str | None = None
    error_summary: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
