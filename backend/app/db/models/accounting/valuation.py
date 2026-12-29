"""Projection & market valuation ORM models (5 tables).

Matches docs/architecture/accounting/ACCOUNTING_DATABASE_SCHEMA.md §3.12-§3.16 (Rev 4).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class CashBalance(Base):
    """Rebuildable per-account, per-currency trade-date, settled, unsettled & unconfirmed cash."""

    __tablename__ = "cash_balances"
    __table_args__ = (
        UniqueConstraint("account_id", "currency", name="account_currency"),
        ForeignKeyConstraint(
            ["account_id", "user_id", "portfolio_id"],
            ["accounts.id", "accounts.user_id", "accounts.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_cash_balances_account_owner",
        ),
        ForeignKeyConstraint(
            ["last_txn_id", "user_id", "portfolio_id", "account_id"],
            [
                "transactions.id",
                "transactions.user_id",
                "transactions.portfolio_id",
                "transactions.account_id",
            ],
            ondelete="RESTRICT",
            name="fk_cash_balances_last_txn_owner",
        ),
        CheckConstraint(
            "char_length(currency) = 3 AND currency = upper(currency)",
            name="currency_iso3",
        ),
        CheckConstraint(
            "unsettled_receivable >= 0 AND unsettled_payable >= 0 "
            "AND unconfirmed_receivable >= 0 AND unconfirmed_payable >= 0",
            name="non_negative_pending_buckets",
        ),
        CheckConstraint(
            "unsettled_balance = unsettled_receivable - unsettled_payable",
            name="unsettled_balance_identity",
        ),
        CheckConstraint(
            "unconfirmed_balance = unconfirmed_receivable - unconfirmed_payable",
            name="unconfirmed_balance_identity",
        ),
        CheckConstraint(
            "trade_date_balance = settled_balance + unsettled_balance + unconfirmed_balance",
            name="trade_date_balance_identity",
        ),
        CheckConstraint(
            "available_balance = settled_balance - unsettled_payable - unconfirmed_payable",
            name="available_balance_identity",
        ),
        CheckConstraint(
            "negative_cash_status IN ("
            "'OK', 'NEGATIVE_SETTLED_UNSETTLED_TIMING', 'NEGATIVE_CASH_OUT_OF_ORDER')",
            name="valid_negative_cash_status",
        ),
        Index("ix_cash_balances_portfolio", "portfolio_id", "currency"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    portfolio_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    account_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    trade_date_balance: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    settled_balance: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    unsettled_receivable: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    unsettled_payable: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    unsettled_balance: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    unconfirmed_receivable: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    unconfirmed_payable: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    unconfirmed_balance: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    available_balance: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    negative_cash_status: Mapped[str] = mapped_column(String(32), nullable=False, default="OK")
    as_of_date: Mapped[date] = mapped_column(Date, nullable=False)
    last_txn_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    recomputed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PositionSnapshot(Base):
    """Dated, rebuildable holding projection recognized on ``trade_date``."""

    __tablename__ = "position_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "portfolio_id", "account_id", "instrument_id", "as_of_date", name="pos_snap_unique"
        ),
        ForeignKeyConstraint(
            ["account_id", "user_id", "portfolio_id"],
            ["accounts.id", "accounts.user_id", "accounts.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_position_snapshots_account_owner",
        ),
        CheckConstraint("quantity >= 0", name="non_negative_quantity"),
        CheckConstraint(
            "freshness_status IN ('FRESH', 'DELAYED', 'STALE', 'MISSING')",
            name="valid_freshness_status",
        ),
        CheckConstraint(
            "valuation_status IN ('COMPLETE', 'ESTIMATED', 'INCOMPLETE')",
            name="valid_valuation_status",
        ),
        CheckConstraint(
            "char_length(native_currency) = 3 AND native_currency = upper(native_currency) "
            "AND char_length(base_currency) = 3 AND base_currency = upper(base_currency)",
            name="currencies_iso3",
        ),
        Index(
            "ix_pos_snap_latest",
            "portfolio_id",
            "is_latest",
            postgresql_where=text("is_latest = true"),
        ),
        Index("ix_pos_snap_user_date", "user_id", "as_of_date"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    portfolio_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    account_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("financial_instruments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    as_of_date: Mapped[date] = mapped_column(Date, nullable=False)
    is_latest: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(28, 12), nullable=False)
    avg_cost_native: Mapped[Decimal] = mapped_column(
        Numeric(24, 10), nullable=False, default=Decimal("0")
    )
    avg_cost_base: Mapped[Decimal] = mapped_column(
        Numeric(24, 10), nullable=False, default=Decimal("0")
    )
    cost_basis_native: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    cost_basis_base: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    native_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    market_price_native: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    price_history_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("price_history.id", ondelete="SET NULL"),
        nullable=True,
    )
    price_timestamp: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    fx_rate_used: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    fx_rate_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("currency_exchange_rates.id", ondelete="SET NULL"),
        nullable=True,
    )
    market_value_native: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    market_value_base: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    unrealized_pnl_native: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    unrealized_pnl_base: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    unrealized_fx_pnl_base: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    realized_pnl_cum_base: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    dividends_cum_base: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    freshness_status: Mapped[str] = mapped_column(String(16), nullable=False)
    valuation_status: Mapped[str] = mapped_column(String(16), nullable=False)
    recomputed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PriceHistory(Base):
    """Historical & latest market prices, MF NAVs, and crypto spot quotes."""

    __tablename__ = "price_history"
    __table_args__ = (
        UniqueConstraint(
            "instrument_id",
            "provider_id",
            "price_timestamp",
            "interval",
            "is_adjusted",
            name="inst_prov_ts_int_adj",
        ),
        CheckConstraint("close_price >= 0", name="non_negative_close_price"),
        CheckConstraint("open_price IS NULL OR open_price >= 0", name="non_negative_open_price"),
        CheckConstraint("interval IN ('1D', '1H', 'SPOT', 'NAV')", name="valid_interval"),
        CheckConstraint(
            "price_type IN ('EOD_CLOSE', 'NAV', 'SPOT', 'DELAYED', 'MANUAL')",
            name="valid_price_type",
        ),
        CheckConstraint(
            "char_length(currency) = 3 AND currency = upper(currency)",
            name="currency_iso3",
        ),
        Index(
            "ix_price_history_latest",
            "instrument_id",
            "is_adjusted",
            "is_latest",
            postgresql_where=text("is_latest = true"),
        ),
        Index("ix_price_history_inst_date", "instrument_id", text("price_date DESC"), "price_type"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("financial_instruments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    provider_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("data_providers.id", ondelete="RESTRICT"),
        nullable=False,
    )
    price_date: Mapped[date] = mapped_column(Date, nullable=False)
    price_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    interval: Mapped[str] = mapped_column(String(8), nullable=False, default="1D")
    price_type: Mapped[str] = mapped_column(String(16), nullable=False)
    is_adjusted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    open_price: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    high_price: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    low_price: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    close_price: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    volume: Mapped[Decimal | None] = mapped_column(Numeric(28, 6), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    is_latest: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    parquet_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    checksum_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)


class CurrencyExchangeRate(Base):
    """Directional FX rates (including explicit stablecoin/crypto quote tickers)."""

    __tablename__ = "currency_exchange_rates"
    __table_args__ = (
        UniqueConstraint(
            "base_currency",
            "quote_currency",
            "rate_date",
            "provider_id",
            "rate_type",
            name="fx_pair_date_prov_type",
        ),
        CheckConstraint("rate > 0", name="positive_rate"),
        CheckConstraint("base_currency <> quote_currency", name="distinct_currency_pair"),
        CheckConstraint(
            "base_currency = upper(base_currency) AND quote_currency = upper(quote_currency)",
            name="uppercase_pair",
        ),
        CheckConstraint(
            "rate_type IN ('REFERENCE_EOD', 'SPOT', 'MANUAL', 'INVERSE_DERIVED')",
            name="valid_rate_type",
        ),
        Index(
            "ix_fx_rates_pair_date",
            "base_currency",
            "quote_currency",
            text("rate_date DESC"),
        ),
        Index(
            "ix_fx_rates_latest",
            "base_currency",
            "quote_currency",
            postgresql_where=text("is_latest = true"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    base_currency: Mapped[str] = mapped_column(String(10), nullable=False)
    quote_currency: Mapped[str] = mapped_column(String(10), nullable=False)
    rate: Mapped[Decimal] = mapped_column(Numeric(20, 10), nullable=False)
    rate_date: Mapped[date] = mapped_column(Date, nullable=False)
    rate_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    rate_type: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("data_providers.id", ondelete="RESTRICT"),
        nullable=False,
    )
    is_latest: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PortfolioValuation(Base):
    """Dated portfolio-level valuation with completeness flags and return metrics."""

    __tablename__ = "portfolio_valuations"
    __table_args__ = (
        UniqueConstraint("portfolio_id", "valuation_date", name="portfolio_val_date"),
        ForeignKeyConstraint(
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_portfolio_valuations_portfolio_owner",
        ),
        CheckConstraint(
            "completeness_status IN ('COMPLETE', 'ESTIMATED', 'INCOMPLETE')",
            name="valid_completeness_status",
        ),
        CheckConstraint(
            "missing_price_count >= 0 AND stale_price_count >= 0 AND missing_fx_count >= 0",
            name="non_negative_issue_counts",
        ),
        CheckConstraint("stale_fx_count >= 0", name="non_negative_stale_fx_count"),
        CheckConstraint(
            "char_length(base_currency) = 3 AND base_currency = upper(base_currency)",
            name="base_currency_iso3",
        ),
        Index(
            "ix_portfolio_valuations_date",
            "user_id",
            "portfolio_id",
            text("valuation_date DESC"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    portfolio_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    valuation_date: Mapped[date] = mapped_column(Date, nullable=False)
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    total_market_value: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    valued_market_value: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    cash_value: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    total_invested_net: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    total_cost_basis: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    unrealized_pnl: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    realized_pnl_cum: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    dividends_cum: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    fees_cum: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    taxes_cum: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    xirr: Mapped[Decimal | None] = mapped_column(Numeric(14, 8), nullable=True)
    cagr: Mapped[Decimal | None] = mapped_column(Numeric(14, 8), nullable=True)
    twr_cumulative: Mapped[Decimal | None] = mapped_column(Numeric(14, 8), nullable=True)
    mwr_cumulative: Mapped[Decimal | None] = mapped_column(Numeric(14, 8), nullable=True)
    completeness_status: Mapped[str] = mapped_column(String(16), nullable=False)
    missing_price_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stale_price_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    missing_fx_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stale_fx_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    allocation_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    warnings_json: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
