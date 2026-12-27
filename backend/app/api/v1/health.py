"""Liveness and readiness endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response, status

from app.api.deps import get_app_settings
from app.config.settings import Settings
from app.core.responses import ApiResponse, ok
from app.db.session import check_db_health

router = APIRouter(tags=["health"])


@router.get("/health", response_model=ApiResponse[dict])
async def liveness(settings: Settings = Depends(get_app_settings)) -> ApiResponse[dict]:
    """Fast process liveness probe (does not query external services)."""
    return ok(
        {
            "status": "ok",
            "service": settings.app_name,
            "version": settings.app_version,
            "autonomy_mode": "recommendation_only",
        }
    )


@router.get("/ready", response_model=ApiResponse[dict])
async def readiness(
    response: Response,
    settings: Settings = Depends(get_app_settings),
) -> ApiResponse[dict]:
    """Readiness probe verifying PostgreSQL connectivity (Redis optional)."""
    db_ok = await check_db_health()
    redis_status = "disabled" if not settings.redis_enabled else "not_configured"
    ready = db_ok
    if not ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ok(
        {
            "status": "ready" if ready else "degraded",
            "checks": {
                "database": "ok" if db_ok else "unreachable",
                "redis": redis_status,
            },
        }
    )
