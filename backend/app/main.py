"""RIAAN Wealth FastAPI modular-monolith entrypoint (Task 2 foundation)."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.accounting.services.market_data_providers.amfi import AmfiNavAdapter
from app.accounting.services.market_data_providers.ccxt_public import CcxtPublicCryptoAdapter
from app.accounting.services.market_data_providers.credentials import KeyringSecretCipher
from app.accounting.services.market_data_providers.fred import FredFxAdapter
from app.accounting.services.market_data_providers.mfapi import MfapiNavAdapter
from app.accounting.services.market_data_providers.nse_bhavcopy import NseBhavcopyAdapter
from app.accounting.services.market_data_providers.rbi_dbie import RbiDbieFxAdapter
from app.accounting.services.market_data_providers.registry import MarketDataAdapterRegistry
from app.accounting.services.market_data_providers.resilience import (
    ProviderResilienceCoordinator,
)
from app.accounting.services.market_data_providers.yfinance_equity import (
    YfinanceEquityAdapter,
)
from app.ai_core.dag.executor import DagResearchOrchestrator
from app.ai_core.orchestrator import ResearchOrchestrator
from app.api.v1 import api_v1_router
from app.config.settings import Settings, get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import RiaanSecurityMiddleware
from app.db.session import dispose_db, get_session_factory, init_db

logger = logging.getLogger("riaan.main")


def _build_provider_keyring(cfg: Settings) -> KeyringSecretCipher:
    """Build and fail-closed-validate versioned provider keyring from Settings."""
    import json as _json

    if cfg.provider_keyring_keys_json is not None:
        try:
            raw_map = _json.loads(cfg.provider_keyring_keys_json.get_secret_value())
        except ValueError as exc:
            raise ValueError("Invalid RIAAN_PROVIDER_KEYRING_KEYS_JSON format.") from exc
        if not isinstance(raw_map, dict) or not raw_map:
            raise ValueError("RIAAN_PROVIDER_KEYRING_KEYS_JSON must be a non-empty JSON object.")
        keys_by_version = {int(k): str(v) for k, v in raw_map.items()}
        return KeyringSecretCipher(
            keys_by_version, primary_version=cfg.provider_keyring_primary_version
        )

    return KeyringSecretCipher(
        {1: cfg.encryption_master_key.get_secret_value()},
        primary_version=1,
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application."""
    cfg = settings or get_settings()
    configure_logging(level=cfg.log_level, json_logs=cfg.log_json)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        logger.info(
            "Starting %s v%s (env=%s, read_only=%s, redis_enabled=%s)",
            cfg.app_name,
            cfg.app_version,
            cfg.env,
            cfg.read_only_mode,
            cfg.redis_enabled,
        )
        app.state.provider_keyring = _build_provider_keyring(cfg)
        registry = MarketDataAdapterRegistry()
        init_db(cfg)
        resilience = ProviderResilienceCoordinator(get_session_factory())
        registry.register(AmfiNavAdapter())
        registry.register(MfapiNavAdapter(resilience=resilience))
        registry.register(NseBhavcopyAdapter(resilience=resilience))
        registry.register(YfinanceEquityAdapter(resilience=resilience))
        registry.register(RbiDbieFxAdapter(resilience=resilience))
        registry.register(FredFxAdapter(resilience=resilience))
        registry.register(CcxtPublicCryptoAdapter(resilience=resilience))
        app.state.market_data_adapter_registry = registry

        stale_orchestrator = ResearchOrchestrator(
            session_factory=get_session_factory(),
            settings=cfg,
            keyring=app.state.provider_keyring,
        )
        stale_dag_orchestrator = DagResearchOrchestrator(
            session_factory=get_session_factory(),
            settings=cfg,
            keyring=app.state.provider_keyring,
        )
        try:
            recovered = await stale_orchestrator.recover_stale_running_runs(
                max_age_seconds=300.0
            )
            recovered_dag = await stale_dag_orchestrator.recover_stale_running_dag_runs(
                max_age_seconds=300.0
            )
            if recovered or recovered_dag:
                logger.info(
                    "Recovered %d stale single and %d stale DAG research run(s) at startup.",
                    recovered,
                    recovered_dag,
                )
        except Exception as exc:
            logger.warning("Startup stale-run recovery skipped: %s", type(exc).__name__)

        async def _periodic_stale_recovery() -> None:
            while True:
                await asyncio.sleep(60.0)
                try:
                    count = await stale_orchestrator.recover_stale_running_runs(
                        max_age_seconds=300.0
                    )
                    count_dag = await stale_dag_orchestrator.recover_stale_running_dag_runs(
                        max_age_seconds=300.0
                    )
                    if count or count_dag:
                        logger.info(
                            "Recovered %d stale single and %d stale DAG research run(s).",
                            count,
                            count_dag,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "Periodic stale-run recovery error: %s", type(exc).__name__
                    )

        recovery_task = asyncio.create_task(_periodic_stale_recovery())
        try:
            yield
        finally:
            recovery_task.cancel()
            await asyncio.gather(recovery_task, return_exceptions=True)
            await dispose_db()
            logger.info("Shutdown complete for %s", cfg.app_name)

    app = FastAPI(
        title=f"{cfg.app_name} API",
        version=cfg.app_version,
        description="Local-first, privacy-first, strictly recommendation-only investment intelligence API.",
        docs_url=f"{cfg.api_prefix}/docs" if cfg.env != "production" else None,
        redoc_url=f"{cfg.api_prefix}/redoc" if cfg.env != "production" else None,
        openapi_url=f"{cfg.api_prefix}/openapi.json" if cfg.env != "production" else None,
        lifespan=lifespan,
    )
    app.state.settings = cfg

    # CORS only when explicit origins are configured (desktop/mobile clients do not use browser CORS).
    if cfg.cors_origins_list:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cfg.cors_origins_list,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        )
    app.add_middleware(RiaanSecurityMiddleware, settings=cfg)

    register_exception_handlers(app)
    app.include_router(api_v1_router, prefix=cfg.api_prefix)
    return app


def __getattr__(name: str):
    # Lazy-create module-level `app` so importing `app.main.create_app` in unit tests
    # does not require production environment variables at import time.
    if name == "app":
        return create_app()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
