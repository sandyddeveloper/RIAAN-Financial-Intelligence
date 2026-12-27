"""RIAAN Wealth FastAPI modular-monolith entrypoint (Task 2 foundation)."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1 import api_v1_router
from app.config.settings import Settings, get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import RiaanSecurityMiddleware
from app.db.session import dispose_db, init_db

logger = logging.getLogger("riaan.main")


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
        init_db(cfg)
        try:
            yield
        finally:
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
