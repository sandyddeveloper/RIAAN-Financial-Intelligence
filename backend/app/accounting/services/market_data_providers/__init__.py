"""Market data provider adapter framework (Phase A2.2)."""

from app.accounting.services.market_data_providers.amfi import AmfiNavAdapter
from app.accounting.services.market_data_providers.base import (
    MarketDataProviderAdapter,
    NormalizedFxQuote,
    NormalizedPriceQuote,
    PriceBatchResult,
    ProviderHealthReport,
    ProviderItemError,
    compute_quote_payload_sha256,
    validate_provider_capabilities,
)
from app.accounting.services.market_data_providers.ccxt_public import CcxtPublicCryptoAdapter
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
    SyncRunFailedError,
)
from app.accounting.services.market_data_providers.fred import FredFxAdapter
from app.accounting.services.market_data_providers.http_client import (
    SecureProviderHttpClient,
    validate_outbound_https_url,
    validate_resolved_ip,
)
from app.accounting.services.market_data_providers.mfapi import MfapiNavAdapter
from app.accounting.services.market_data_providers.nse_bhavcopy import NseBhavcopyAdapter
from app.accounting.services.market_data_providers.provider_service import (
    MarketDataProviderManagementService,
)
from app.accounting.services.market_data_providers.rbi_dbie import RbiDbieFxAdapter
from app.accounting.services.market_data_providers.registry import (
    MarketDataAdapterRegistry,
)
from app.accounting.services.market_data_providers.resilience import (
    DispatchPermit,
    ProviderResilienceCoordinator,
)
from app.accounting.services.market_data_providers.sanitizer import (
    sanitize_provider_error_summary,
)
from app.accounting.services.market_data_providers.symbol_resolver import (
    AmbiguousIdentifierError,
    InstrumentSymbolResolver,
)
from app.accounting.services.market_data_providers.sync_service import (
    MarketDataSyncService,
    SyncRunResult,
)
from app.accounting.services.market_data_providers.yfinance_equity import (
    YfinanceEquityAdapter,
)

__all__ = [
    "AmbiguousIdentifierError",
    "AmfiNavAdapter",
    "CcxtPublicCryptoAdapter",
    "DispatchPermit",
    "FredFxAdapter",
    "InstrumentSymbolResolver",
    "KeyringSecretCipher",
    "MarketDataAdapterRegistry",
    "MarketDataProviderAdapter",
    "MarketDataProviderManagementService",
    "MarketDataSyncService",
    "MfapiNavAdapter",
    "NormalizedFxQuote",
    "NormalizedPriceQuote",
    "NseBhavcopyAdapter",
    "PriceBatchResult",
    "ProviderAuthError",
    "ProviderCircuitOpenError",
    "ProviderCredentialDecryptionError",
    "ProviderCredentialResolver",
    "ProviderDataValidationError",
    "ProviderError",
    "ProviderHealthReport",
    "ProviderItemError",
    "ProviderRateLimitError",
    "ProviderResilienceCoordinator",
    "ProviderResourceNotFoundError",
    "ProviderSsrfBlockedError",
    "ProviderSymbolNotFoundError",
    "ProviderTransientError",
    "RbiDbieFxAdapter",
    "ResolvedProviderCredential",
    "SecureProviderHttpClient",
    "SyncRunFailedError",
    "SyncRunResult",
    "YfinanceEquityAdapter",
    "compute_quote_payload_sha256",
    "sanitize_provider_error_summary",
    "validate_outbound_https_url",
    "validate_provider_capabilities",
    "validate_resolved_ip",
]
