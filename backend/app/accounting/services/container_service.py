"""Application services for Portfolios, Accounts, and Instrument reference reads."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.errors import InvalidFinancialValueError
from app.accounting.repositories.containers import (
    AccountRepository,
    InstrumentRepository,
    PortfolioRepository,
)
from app.accounting.schemas.accounts import (
    AccountOutput,
    CreateAccountRequest,
    InstrumentOutput,
)
from app.accounting.schemas.portfolios import (
    CreatePortfolioRequest,
    PortfolioOutput,
    UpdatePortfolioRequest,
)
from app.accounting.services.validation import classify_integrity_error
from app.accounting.types import validate_iso_currency
from app.core.audit import append_audit_event
from app.core.crypto import SecretCipher, mask_reference
from app.core.exceptions import ConflictError, NotFoundError
from app.db.models.accounting import Account, FinancialInstrument, Portfolio

_VALID_ACCOUNT_TYPES = frozenset(
    {
        "demat_equity",
        "mf_folio",
        "global_brokerage",
        "crypto_exchange",
        "crypto_wallet",
        "cash_broker",
        "cash_bank",
        "retirement",
    }
)


def _to_portfolio_output(p: Portfolio) -> PortfolioOutput:
    return PortfolioOutput(
        id=p.id,
        name=p.name,
        description=p.description,
        base_currency=p.base_currency,
        cost_basis_method=p.cost_basis_method,
        tax_basis_method=p.tax_basis_method,
        is_default=p.is_default,
        is_active=p.is_active,
        created_at=p.created_at,
        updated_at=p.updated_at,
    )


def _to_account_output(a: Account) -> AccountOutput:
    return AccountOutput(
        id=a.id,
        portfolio_id=a.portfolio_id,
        broker_connection_id=a.broker_connection_id,
        account_type=a.account_type,
        institution_name=a.institution_name,
        label=a.label,
        external_ref_masked=a.external_ref_masked,
        base_currency=a.base_currency,
        is_active=a.is_active,
        metadata=a.metadata_json,
        created_at=a.created_at,
        updated_at=a.updated_at,
    )


def _to_instrument_output(inst: FinancialInstrument) -> InstrumentOutput:
    return InstrumentOutput(
        id=inst.id,
        category_id=inst.category_id,
        canonical_symbol=inst.canonical_symbol,
        name=inst.name,
        exchange_code=inst.exchange_code,
        currency=inst.currency,
        country_code=inst.country_code,
        sector=inst.sector,
        allows_fractional=inst.allows_fractional,
        quantity_scale=inst.quantity_scale,
        valuation_basis=inst.valuation_basis,
        is_active=inst.is_active,
    )


class PortfolioService:
    """Ownership-scoped portfolio lifecycle orchestration."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._repo = PortfolioRepository(db)

    async def _lock_user_portfolios(self, *, user_id: UUID) -> None:
        await self._db.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('riaan:user-portfolios:' || :uid, 0)"
                ")"
            ),
            {"uid": str(user_id)},
        )

    async def create_portfolio(
        self, *, user_id: UUID, req: CreatePortfolioRequest
    ) -> PortfolioOutput:
        name = req.name.strip()
        if not name:
            raise InvalidFinancialValueError("Portfolio name cannot be blank.")
        base_ccy = validate_iso_currency(req.base_currency, field_name="base_currency")

        await self._lock_user_portfolios(user_id=user_id)
        existing = await self._repo.get_by_name(user_id=user_id, name=name)
        if existing is not None:
            raise ConflictError(f"Portfolio '{name}' already exists.")

        if req.is_default:
            await self._repo.clear_default_for_user(user_id=user_id)

        portfolio = Portfolio(
            user_id=user_id,
            name=name,
            description=req.description.strip() if req.description else None,
            base_currency=base_ccy,
            cost_basis_method=req.cost_basis_method.value,
            tax_basis_method=req.tax_basis_method.value,
            is_default=req.is_default,
            is_active=True,
        )
        try:
            await self._repo.create(portfolio)
            await append_audit_event(
                self._db,
                event_type="accounting.portfolio.created",
                actor_type="user",
                actor_id=user_id,
                resource_type="portfolio",
                resource_id=str(portfolio.id),
                action_metadata={"base_currency": base_ccy, "is_default": portfolio.is_default},
            )
        except IntegrityError as exc:
            classify_integrity_error(exc)

        return _to_portfolio_output(portfolio)

    async def list_portfolios(
        self, *, user_id: UUID, active_only: bool = True
    ) -> list[PortfolioOutput]:
        rows = await self._repo.list_by_user(user_id=user_id, active_only=active_only)
        return [_to_portfolio_output(row) for row in rows]

    async def get_portfolio(self, *, user_id: UUID, portfolio_id: UUID) -> PortfolioOutput:
        row = await self._repo.get_by_id(user_id=user_id, portfolio_id=portfolio_id)
        if row is None:
            raise NotFoundError("Portfolio not found.")
        return _to_portfolio_output(row)

    async def update_portfolio(
        self, *, user_id: UUID, portfolio_id: UUID, req: UpdatePortfolioRequest
    ) -> PortfolioOutput:
        await self._lock_user_portfolios(user_id=user_id)
        row = await self._repo.get_by_id(user_id=user_id, portfolio_id=portfolio_id)
        if row is None:
            raise NotFoundError("Portfolio not found.")

        changed: list[str] = []
        if req.name is not None:
            trimmed = req.name.strip()
            if not trimmed:
                raise InvalidFinancialValueError("Portfolio name cannot be blank.")
            if trimmed != row.name:
                dup = await self._repo.get_by_name(user_id=user_id, name=trimmed)
                if dup is not None and dup.id != row.id:
                    raise ConflictError(f"Portfolio '{trimmed}' already exists.")
                row.name = trimmed
                changed.append("name")

        if req.description is not None:
            row.description = req.description.strip() or None
            changed.append("description")

        if req.is_active is False and req.is_default is True:
            raise InvalidFinancialValueError("An inactive portfolio cannot be set as default.")
        if req.is_default is True and not row.is_active and req.is_active is not True:
            raise InvalidFinancialValueError("An inactive portfolio cannot be set as default.")

        if req.is_default is not None:
            if req.is_default and not row.is_default:
                await self._repo.clear_default_for_user(user_id=user_id)
            row.is_default = req.is_default
            changed.append("is_default")

        if req.is_active is not None:
            row.is_active = req.is_active
            changed.append("is_active")
            if not req.is_active and row.is_default:
                row.is_default = False
                if "is_default" not in changed:
                    changed.append("is_default")

        try:
            await self._repo.flush()
            await append_audit_event(
                self._db,
                event_type="accounting.portfolio.updated",
                actor_type="user",
                actor_id=user_id,
                resource_type="portfolio",
                resource_id=str(row.id),
                action_metadata={"fields": changed},
            )
        except IntegrityError as exc:
            classify_integrity_error(exc)

        return _to_portfolio_output(row)


class AccountService:
    """Ownership-scoped custody/brokerage/cash account orchestration."""

    def __init__(self, db: AsyncSession, cipher: SecretCipher | None = None) -> None:
        self._db = db
        self._cipher = cipher
        self._portfolio_repo = PortfolioRepository(db)
        self._account_repo = AccountRepository(db)

    async def create_account(
        self, *, user_id: UUID, portfolio_id: UUID, req: CreateAccountRequest
    ) -> AccountOutput:
        portfolio = await self._portfolio_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")

        acct_type = req.account_type.strip().lower()
        if acct_type not in _VALID_ACCOUNT_TYPES:
            raise InvalidFinancialValueError(
                f"Invalid account_type '{acct_type}'. Allowed: {sorted(_VALID_ACCOUNT_TYPES)}."
            )

        institution = req.institution_name.strip()
        label = req.label.strip()
        if not institution or not label:
            raise InvalidFinancialValueError("institution_name and label must not be blank.")

        base_ccy = validate_iso_currency(req.base_currency, field_name="base_currency")

        if req.broker_connection_id is not None:
            conn = await self._account_repo.get_owned_broker_connection(
                user_id=user_id, broker_connection_id=req.broker_connection_id
            )
            if conn is None:
                raise NotFoundError("Broker connection not found.")

        dup = await self._account_repo.get_by_portfolio_label(
            user_id=user_id, portfolio_id=portfolio.id, label=label
        )
        if dup is not None:
            raise ConflictError(f"Account label '{label}' already exists in this portfolio.")

        ext_encrypted: str | None = None
        ext_masked: str | None = None
        if req.external_ref is not None and req.external_ref.strip():
            raw_ref = req.external_ref.strip()
            ext_masked = mask_reference(raw_ref)
            if self._cipher is not None:
                ext_encrypted = self._cipher.encrypt(raw_ref)

        account = Account(
            user_id=user_id,
            portfolio_id=portfolio.id,
            broker_connection_id=req.broker_connection_id,
            account_type=acct_type,
            institution_name=institution,
            label=label,
            external_ref_encrypted=ext_encrypted,
            external_ref_masked=ext_masked,
            base_currency=base_ccy,
            is_active=True,
            metadata_json=dict(req.metadata),
        )
        try:
            await self._account_repo.create(account)
            await append_audit_event(
                self._db,
                event_type="accounting.account.created",
                actor_type="user",
                actor_id=user_id,
                resource_type="account",
                resource_id=str(account.id),
                action_metadata={"portfolio_id": str(portfolio.id), "account_type": acct_type},
            )
        except IntegrityError as exc:
            classify_integrity_error(exc)

        return _to_account_output(account)

    async def list_accounts(
        self, *, user_id: UUID, portfolio_id: UUID, active_only: bool = True
    ) -> list[AccountOutput]:
        portfolio = await self._portfolio_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")
        rows = await self._account_repo.list_by_portfolio(
            user_id=user_id, portfolio_id=portfolio.id, active_only=active_only
        )
        return [_to_account_output(row) for row in rows]

    async def get_account(
        self, *, user_id: UUID, portfolio_id: UUID, account_id: UUID
    ) -> AccountOutput:
        portfolio = await self._portfolio_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")
        row = await self._account_repo.get_by_id(
            user_id=user_id, account_id=account_id, portfolio_id=portfolio.id
        )
        if row is None:
            raise NotFoundError("Account not found in portfolio.")
        return _to_account_output(row)


class InstrumentQueryService:
    """Read-only lookup service for canonical ``FinancialInstrument`` records."""

    def __init__(self, db: AsyncSession) -> None:
        self._repo = InstrumentRepository(db)

    async def list_instruments(
        self,
        *,
        search: str | None = None,
        exchange_code: str | None = None,
        active_only: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[InstrumentOutput], int]:
        rows, total = await self._repo.list_instruments(
            search=search,
            exchange_code=exchange_code,
            active_only=active_only,
            limit=limit,
            offset=offset,
        )
        return [_to_instrument_output(r) for r in rows], total

    async def get_instrument(self, *, instrument_id: UUID) -> InstrumentOutput:
        row = await self._repo.get_by_id(instrument_id=instrument_id)
        if row is None:
            raise NotFoundError("Financial instrument not found.")
        return _to_instrument_output(row)
