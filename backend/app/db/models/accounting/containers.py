"""Accounting container & reference ORM models (5 tables).

Matches docs/architecture/accounting/ACCOUNTING_DATABASE_SCHEMA.md §3.1-§3.5 (Rev 4).
"""

from __future__ import annotations

from datetime import date
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UtcTimestampMixin


class Portfolio(Base, UtcTimestampMixin):
    """Top-level logical wealth container scoped to a single owner."""

    __tablename__ = "portfolios"
    __table_args__ = (
        UniqueConstraint("user_id", "name", name="user_portfolio_name"),
        UniqueConstraint("id", "user_id", name="id_user_id"),
        CheckConstraint(
            "char_length(base_currency) = 3 AND base_currency = upper(base_currency)",
            name="base_currency_iso3",
        ),
        CheckConstraint(
            "cost_basis_method IN ('fifo', 'weighted_average', 'specific_id')",
            name="valid_cost_basis_method",
        ),
        CheckConstraint(
            "tax_basis_method IN ('fifo', 'weighted_average', 'specific_id')",
            name="valid_tax_basis_method",
        ),
        Index(
            "uq_portfolios_one_default_per_user",
            "user_id",
            unique=True,
            postgresql_where=text("is_default = true"),
        ),
        Index("ix_portfolios_user_active", "user_id", "is_active"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    cost_basis_method: Mapped[str] = mapped_column(
        String(24), nullable=False, default="weighted_average"
    )
    tax_basis_method: Mapped[str] = mapped_column(String(24), nullable=False, default="fifo")
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class Account(Base, UtcTimestampMixin):
    """Custody, demat, MF folio, brokerage, cash, or crypto wallet inside a portfolio."""

    __tablename__ = "accounts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_accounts_portfolio_owner",
        ),
        UniqueConstraint("id", "user_id", "portfolio_id", name="id_user_portfolio"),
        UniqueConstraint("portfolio_id", "label", name="portfolio_account_label"),
        CheckConstraint(
            "account_type IN ("
            "'demat_equity', 'mf_folio', 'global_brokerage', 'crypto_exchange', "
            "'crypto_wallet', 'cash_broker', 'cash_bank', 'retirement')",
            name="valid_account_type",
        ),
        CheckConstraint(
            "char_length(base_currency) = 3 AND base_currency = upper(base_currency)",
            name="base_currency_iso3",
        ),
        Index("ix_accounts_user_portfolio", "user_id", "portfolio_id", "is_active"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    portfolio_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    broker_connection_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("broker_connections.id", ondelete="SET NULL"),
        nullable=True,
    )
    account_type: Mapped[str] = mapped_column(String(32), nullable=False)
    institution_name: Mapped[str] = mapped_column(String(100), nullable=False)
    label: Mapped[str] = mapped_column(String(100), nullable=False)
    external_ref_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    external_ref_masked: Mapped[str | None] = mapped_column(String(32), nullable=True)
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class AssetCategory(Base, UtcTimestampMixin):
    """Reference defaults defining accounting semantics for the 7 asset classes."""

    __tablename__ = "asset_categories"
    __table_args__ = (
        CheckConstraint(
            "asset_group IN ('equity', 'mutual_fund', 'etf', 'crypto', 'cash')",
            name="valid_asset_group",
        ),
        CheckConstraint(
            "default_quantity_scale BETWEEN 0 AND 12",
            name="valid_default_qty_scale",
        ),
        CheckConstraint(
            "default_valuation_basis IN ('market_close', 'nav_eod', 'spot_24x7', 'par_value')",
            name="valid_default_valuation_basis",
        ),
        CheckConstraint("default_stale_hours > 0", name="positive_stale_hours"),
        CheckConstraint("settlement_days >= 0", name="non_negative_settlement_days"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    asset_group: Mapped[str] = mapped_column(String(24), nullable=False)
    default_allows_fractional: Mapped[bool] = mapped_column(Boolean, nullable=False)
    default_quantity_scale: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    default_valuation_basis: Mapped[str] = mapped_column(String(24), nullable=False)
    default_stale_hours: Mapped[int] = mapped_column(Integer, nullable=False)
    default_tax_basis_method: Mapped[str] = mapped_column(
        String(24), nullable=False, default="fifo"
    )
    default_perf_basis_method: Mapped[str] = mapped_column(
        String(24), nullable=False, default="weighted_average"
    )
    settlement_days: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)


class FinancialInstrument(Base, UtcTimestampMixin):
    """Canonical identity of a security, MF scheme, ETF, crypto asset, or cash currency."""

    __tablename__ = "financial_instruments"
    __table_args__ = (
        UniqueConstraint(
            "exchange_code", "canonical_symbol", "currency", name="exchange_symbol_currency"
        ),
        CheckConstraint("quantity_scale BETWEEN 0 AND 12", name="valid_quantity_scale"),
        CheckConstraint(
            "char_length(currency) = 3 AND currency = upper(currency)",
            name="currency_iso3",
        ),
        CheckConstraint(
            "valuation_basis IN ('market_close', 'nav_eod', 'spot_24x7', 'par_value')",
            name="valid_valuation_basis",
        ),
        # Short/liability positions are deferred beyond Task 3.2 (aligns with position_snapshots >= 0).
        CheckConstraint("allows_short = false", name="short_positions_deferred"),
        Index("ix_financial_instruments_category", "category_id", "is_active"),
        Index("ix_financial_instruments_exchange_symbol", "exchange_code", "canonical_symbol"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    category_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("asset_categories.id", ondelete="RESTRICT"),
        nullable=False,
    )
    canonical_symbol: Mapped[str] = mapped_column(String(48), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    exchange_code: Mapped[str] = mapped_column(String(20), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    country_code: Mapped[str | None] = mapped_column(String(2), nullable=True)
    sector: Mapped[str | None] = mapped_column(String(80), nullable=True)
    allows_fractional: Mapped[bool] = mapped_column(Boolean, nullable=False)
    quantity_scale: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    valuation_basis: Mapped[str] = mapped_column(String(24), nullable=False)
    allows_short: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class InstrumentIdentifier(Base, UtcTimestampMixin):
    """Time-bounded external instrument identifiers (ISIN, AMFI code, NSE ticker, etc.)."""

    __tablename__ = "instrument_identifiers"
    __table_args__ = (
        UniqueConstraint("id_type", "id_value", "effective_from", name="type_value_effective"),
        CheckConstraint(
            "id_type IN ("
            "'isin', 'amfi_code', 'nse_symbol', 'bse_scrip', 'yahoo_ticker', "
            "'cusip', 'figi', 'coingecko_id', 'rta_code', 'groww_symbol', 'other')",
            name="valid_id_type",
        ),
        CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="valid_effective_range",
        ),
        Index("ix_instrument_identifiers_lookup", "id_type", "id_value"),
        Index("ix_instrument_identifiers_instrument", "instrument_id", "id_type"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("financial_instruments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    id_type: Mapped[str] = mapped_column(String(24), nullable=False)
    id_value: Mapped[str] = mapped_column(String(80), nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False, default=date(1900, 1, 1))
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
