"""Market data provider adapter framework (Phase A2.2)."""

from app.accounting.services.market_data_providers.base import (
    MarketDataProviderAdapter,
    NormalizedFxQuote,
    NormalizedPriceQuote,
    ProviderHealthReport,
    compute_quote_payload_sha256,
    validate_provider_capabilities,
)
from app.accounting.services.market_data_providers.credentials import (
    KeyringSecretCipher,
    ProviderCredentialResolver,
    ResolvedProviderCredential,
)
from app.accounting.services.market_data_providers.errors import (
    ProviderAuthError,
    ProviderCircuitOpenError,
    ProviderCredentialDecryptionError,
    ProviderDataValidationError,
    ProviderError,
    ProviderRateLimitError,
    ProviderResourceNotFoundError,
    ProviderSsrfBlockedError,
    ProviderSymbolNotFoundError,
    ProviderTransientError,
)
from app.accounting.services.market_data_providers.http_client import (
    SecureProviderHttpClient,
    validate_outbound_https_url,
    validate_resolved_ip,
)
from app.accounting.services.market_data_providers.resilience import (
    DispatchPermit,
    ProviderResilienceCoordinator,
)

__all__ = [
    "DispatchPermit",
    "KeyringSecretCipher",
    "MarketDataProviderAdapter",
    "NormalizedFxQuote",
    "NormalizedPriceQuote",
    "ProviderAuthError",
    "ProviderCircuitOpenError",
    "ProviderCredentialDecryptionError",
    "ProviderCredentialResolver",
    "ProviderDataValidationError",
    "ProviderError",
    "ProviderHealthReport",
    "ProviderRateLimitError",
    "ProviderResilienceCoordinator",
    "ProviderResourceNotFoundError",
    "ProviderSsrfBlockedError",
    "ProviderSymbolNotFoundError",
    "ProviderTransientError",
    "ResolvedProviderCredential",
    "SecureProviderHttpClient",
    "compute_quote_payload_sha256",
    "validate_outbound_https_url",
    "validate_provider_capabilities",
    "validate_resolved_ip",
]
