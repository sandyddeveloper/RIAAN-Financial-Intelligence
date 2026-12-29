"""Controlled SQLAlchemy 2.x repository layer for RIAAN accounting.

Repositories encapsulate parameterized, ownership-enforcing queries without
managing transaction commits (transaction boundaries belong to services).
"""

from app.accounting.repositories.containers import (
    AccountRepository,
    InstrumentRepository,
    PortfolioRepository,
)
from app.accounting.repositories.ledger import (
    CorporateActionRepository,
    TransactionRepository,
)
from app.accounting.repositories.projections import (
    CashBalanceRepository,
    PositionSnapshotRepository,
)
from app.accounting.repositories.reads import (
    IngestionReadRepository,
    ValuationReadRepository,
)

__all__ = [
    "AccountRepository",
    "CashBalanceRepository",
    "CorporateActionRepository",
    "IngestionReadRepository",
    "InstrumentRepository",
    "PortfolioRepository",
    "PositionSnapshotRepository",
    "TransactionRepository",
    "ValuationReadRepository",
]
