"""Provider error taxonomy for market data adapters (Phase A2.2)."""

from __future__ import annotations

from fastapi import status

from app.core.exceptions import RiaanError


class ProviderError(Exception):
    """Base error for all market data provider operations."""

    def __init__(
        self,
        message: str,
        *,
        is_transient: bool = False,
        trips_circuit: bool = False,
        failure_category: str = "PROVIDER_ERROR",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.is_transient = is_transient
        self.trips_circuit = trips_circuit
        self.failure_category = failure_category


class ProviderTransientError(ProviderError):
    """Retryable transport/5xx/timeout failure that counts toward circuit-breaker trips."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        failure_category: str = "TRANSIENT_PROVIDER_ERROR",
    ) -> None:
        super().__init__(
            message,
            is_transient=True,
            trips_circuit=True,
            failure_category=failure_category,
        )
        self.status_code = status_code


class ProviderRateLimitError(ProviderError):
    """Rate limit exceeded (local RPM window or HTTP 429)."""

    def __init__(
        self,
        message: str,
        *,
        retry_after_seconds: float | None = None,
        is_remote_429: bool = False,
    ) -> None:
        super().__init__(
            message,
            is_transient=is_remote_429,
            trips_circuit=is_remote_429,
            failure_category="RATE_LIMITED",
        )
        self.retry_after_seconds = retry_after_seconds
        self.is_remote_429 = is_remote_429


class ProviderCircuitOpenError(ProviderError):
    """Provider circuit breaker is open or half-open probe capacity is exhausted."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            is_transient=False,
            trips_circuit=False,
            failure_category="CIRCUIT_OPEN",
        )


class ProviderAuthError(ProviderError):
    """Authentication/authorization failure (HTTP 401/403). Does not trip availability circuit."""

    def __init__(self, message: str, *, status_code: int = 401) -> None:
        super().__init__(
            message,
            is_transient=False,
            trips_circuit=False,
            failure_category="AUTH_FAILED",
        )
        self.status_code = status_code


class ProviderCredentialDecryptionError(ProviderError):
    """Stored provider credential could not be decrypted or key version is unavailable."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            is_transient=False,
            trips_circuit=False,
            failure_category="CREDENTIAL_DECRYPTION_FAILED",
        )


class ProviderSymbolNotFoundError(ProviderError):
    """Requested instrument/symbol was not found by the provider or identifier mapping."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            is_transient=False,
            trips_circuit=False,
            failure_category="SYMBOL_NOT_FOUND",
        )


class ProviderResourceNotFoundError(ProviderError):
    """Generic HTTP 404 resource-not-found error (adapter decides if symbol is missing)."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            is_transient=False,
            trips_circuit=False,
            failure_category="RESOURCE_NOT_FOUND",
        )


class ProviderDataValidationError(ProviderError):
    """Provider returned malformed, non-Decimal, or OHLC-inconsistent quote data."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            is_transient=False,
            trips_circuit=False,
            failure_category="INVALID_PROVIDER_PAYLOAD",
        )


class ProviderSsrfBlockedError(ProviderError):
    """Outbound provider request blocked by HTTPS allowlist or private/metadata IP guard."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            is_transient=False,
            trips_circuit=False,
            failure_category="SSRF_BLOCKED",
        )


class SyncRunFailedError(RiaanError):
    """API-layer error carrying durable sync_run_id when a committed sync run fails."""

    error_code = "MARKET_DATA_SYNC_FAILED"

    def __init__(
        self,
        message: str,
        *,
        sync_run_id: str,
        failure_category: str,
        status_code: int = status.HTTP_422_UNPROCESSABLE_CONTENT,
    ) -> None:
        super().__init__(
            message,
            details={
                "sync_run_id": sync_run_id,
                "status": "FAILED",
                "failure_category": failure_category,
            },
            status_code=status_code,
        )
