"""Repositories for accounting containers and financial instruments."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.accounting import Account, FinancialInstrument, Portfolio
from app.db.models.connections import BrokerConnection


class PortfolioRepository:
    """Ownership-scoped repository for ``Portfolio`` records and portfolio locks."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get_by_id(self, *, user_id: UUID, portfolio_id: UUID) -> Portfolio | None:
        stmt = select(Portfolio).where(
            Portfolio.id == portfolio_id,
            Portfolio.user_id == user_id,
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def list_by_user(self, *, user_id: UUID, active_only: bool = True) -> list[Portfolio]:
        stmt = select(Portfolio).where(Portfolio.user_id == user_id)
        if active_only:
            stmt = stmt.where(Portfolio.is_active.is_(True))
        stmt = stmt.order_by(Portfolio.created_at.asc())
        return list((await self._db.execute(stmt)).scalars().all())

    async def create(self, portfolio: Portfolio) -> Portfolio:
        self._db.add(portfolio)
        await self._db.flush()
        return portfolio

    async def clear_default_for_user(self, *, user_id: UUID) -> None:
        stmt = (
            update(Portfolio)
            .where(Portfolio.user_id == user_id, Portfolio.is_default.is_(True))
            .values(is_default=False)
        )
        await self._db.execute(stmt)

    async def get_by_name(self, *, user_id: UUID, name: str) -> Portfolio | None:
        stmt = select(Portfolio).where(Portfolio.user_id == user_id, Portfolio.name == name)
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def flush(self) -> None:
        await self._db.flush()

    async def acquire_portfolio_lock(self, *, portfolio_id: UUID) -> None:
        """Acquire a transaction-scoped PostgreSQL advisory lock for this portfolio."""
        await self._db.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('riaan:portfolio:' || :pid, 0)"
                ")"
            ),
            {"pid": str(portfolio_id)},
        )


class AccountRepository:
    """Ownership-scoped repository for ``Account`` records."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get_by_id(
        self,
        *,
        user_id: UUID,
        account_id: UUID,
        portfolio_id: UUID | None = None,
    ) -> Account | None:
        stmt = select(Account).where(
            Account.id == account_id,
            Account.user_id == user_id,
        )
        if portfolio_id is not None:
            stmt = stmt.where(Account.portfolio_id == portfolio_id)
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def list_by_portfolio(
        self, *, user_id: UUID, portfolio_id: UUID, active_only: bool = True
    ) -> list[Account]:
        stmt = select(Account).where(
            Account.user_id == user_id,
            Account.portfolio_id == portfolio_id,
        )
        if active_only:
            stmt = stmt.where(Account.is_active.is_(True))
        stmt = stmt.order_by(Account.created_at.asc())
        return list((await self._db.execute(stmt)).scalars().all())

    async def create(self, account: Account) -> Account:
        self._db.add(account)
        await self._db.flush()
        return account

    async def get_by_portfolio_label(
        self, *, user_id: UUID, portfolio_id: UUID, label: str
    ) -> Account | None:
        stmt = select(Account).where(
            Account.user_id == user_id,
            Account.portfolio_id == portfolio_id,
            Account.label == label,
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_owned_broker_connection(
        self, *, user_id: UUID, broker_connection_id: UUID
    ) -> BrokerConnection | None:
        stmt = select(BrokerConnection).where(
            BrokerConnection.id == broker_connection_id,
            BrokerConnection.user_id == user_id,
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()


class InstrumentRepository:
    """Read repository for canonical ``FinancialInstrument`` records."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get_by_id(self, *, instrument_id: UUID) -> FinancialInstrument | None:
        stmt = select(FinancialInstrument).where(FinancialInstrument.id == instrument_id)
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_many_by_ids(
        self, *, instrument_ids: set[UUID]
    ) -> dict[UUID, FinancialInstrument]:
        if not instrument_ids:
            return {}
        stmt = select(FinancialInstrument).where(FinancialInstrument.id.in_(instrument_ids))
        rows = (await self._db.execute(stmt)).scalars().all()
        return {row.id: row for row in rows}

    async def get_by_exchange_symbol(
        self, *, exchange_code: str, canonical_symbol: str, currency: str
    ) -> FinancialInstrument | None:
        stmt = select(FinancialInstrument).where(
            FinancialInstrument.exchange_code == exchange_code,
            FinancialInstrument.canonical_symbol == canonical_symbol,
            FinancialInstrument.currency == currency,
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def list_instruments(
        self,
        *,
        search: str | None = None,
        exchange_code: str | None = None,
        active_only: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[FinancialInstrument], int]:
        base = select(FinancialInstrument)
        count_stmt = select(func.count()).select_from(FinancialInstrument)
        if active_only:
            base = base.where(FinancialInstrument.is_active.is_(True))
            count_stmt = count_stmt.where(FinancialInstrument.is_active.is_(True))
        if exchange_code is not None:
            ex = exchange_code.strip().upper()
            base = base.where(FinancialInstrument.exchange_code == ex)
            count_stmt = count_stmt.where(FinancialInstrument.exchange_code == ex)
        if search is not None and search.strip():
            pattern = f"%{search.strip()}%"
            cond = FinancialInstrument.canonical_symbol.ilike(pattern) | FinancialInstrument.name.ilike(pattern)
            base = base.where(cond)
            count_stmt = count_stmt.where(cond)

        total = int((await self._db.execute(count_stmt)).scalar_one())
        stmt = (
            base.order_by(FinancialInstrument.canonical_symbol.asc(), FinancialInstrument.id.asc())
            .limit(limit)
            .offset(offset)
        )
        rows = list((await self._db.execute(stmt)).scalars().all())
        return rows, total
