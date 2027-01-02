"""API v1 router assembly."""

from __future__ import annotations

from fastapi import APIRouter

from app.accounting.api import accounting_router
from app.api.v1 import audit, auth, connections, health, providers, research, settings, system

api_v1_router = APIRouter()
api_v1_router.include_router(health.router)
api_v1_router.include_router(auth.router)
api_v1_router.include_router(settings.router)
api_v1_router.include_router(connections.router)
api_v1_router.include_router(providers.router)
api_v1_router.include_router(audit.router)
api_v1_router.include_router(system.router)
api_v1_router.include_router(accounting_router)
api_v1_router.include_router(research.router)
