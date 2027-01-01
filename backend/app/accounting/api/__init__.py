"""Accounting API router assembly."""

from __future__ import annotations

from fastapi import APIRouter

from app.accounting.api import (
    accounts,
    cash,
    corporate_actions,
    ingestion,
    market_data,
    portfolios,
    positions,
    reconciliation,
    tax_lots,
    transactions,
    valuations,
)

accounting_router = APIRouter()
accounting_router.include_router(portfolios.router)
accounting_router.include_router(accounts.router)
accounting_router.include_router(transactions.router)
accounting_router.include_router(positions.router)
accounting_router.include_router(cash.router)
accounting_router.include_router(valuations.router)
accounting_router.include_router(reconciliation.router)
accounting_router.include_router(corporate_actions.router)
accounting_router.include_router(market_data.router)
accounting_router.include_router(ingestion.router)
accounting_router.include_router(tax_lots.router)
