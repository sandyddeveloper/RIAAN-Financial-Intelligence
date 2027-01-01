"""Immutable double-entry ledger & corporate-action ORM models (6 tables).

Matches docs/architecture/accounting/ACCOUNTING_DATABASE_SCHEMA.md §3.6-§3.11 (Rev 4).
Includes PostgreSQL ``xid8`` custom column type for closed posting-boundary sealing.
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
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import UserDefinedType

from app.db.base import Base, UtcTimestampMixin, utc_now


class XID8(UserDefinedType):
    """PostgreSQL 13+ non-wrapping 64-bit transaction identifier (``xid8``)."""

    cache_ok = True

    def get_col_spec(self, **_kw: Any) -> str:
        return "xid8"


class Transaction(Base):
    """Immutable double-entry ledger header with ``created_txid`` posting seal."""

    __tablename__ = "transactions"
    __table_args__ = (
        UniqueConstraint("portfolio_id", "dedup_hash", name="portfolio_dedup_hash"),
        UniqueConstraint("reverses_txn_id", name="unique_reversal_target"),
        UniqueConstraint("portfolio_id", "trade_date", "sequence_no", name="portfolio_date_seq"),
        UniqueConstraint("id", "user_id", "portfolio_id", "account_id", name="id_user_port_acct"),
        UniqueConstraint("id", "user_id", "portfolio_id", name="id_user_port"),
        ForeignKeyConstraint(
            ["account_id", "user_id", "portfolio_id"],
            ["accounts.id", "accounts.user_id", "accounts.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_transactions_account_owner",
        ),
        ForeignKeyConstraint(
            ["import_id", "user_id", "portfolio_id"],
            ["external_imports.id", "external_imports.user_id", "external_imports.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_transactions_import_owner",
        ),
        ForeignKeyConstraint(
            ["import_record_id", "import_id", "user_id", "portfolio_id"],
            [
                "import_records.id",
                "import_records.import_id",
                "import_records.user_id",
                "import_records.portfolio_id",
            ],
            ondelete="RESTRICT",
            name="fk_transactions_import_record_owner",
        ),
        ForeignKeyConstraint(
            [
                "corporate_action_application_id",
                "corporate_action_id",
                "user_id",
                "portfolio_id",
                "account_id",
            ],
            [
                "corporate_action_applications.id",
                "corporate_action_applications.corporate_action_id",
                "corporate_action_applications.user_id",
                "corporate_action_applications.portfolio_id",
                "corporate_action_applications.account_id",
            ],
            ondelete="RESTRICT",
            name="fk_transactions_ca_app_owner",
        ),
        ForeignKeyConstraint(
            ["reverses_txn_id", "user_id", "portfolio_id", "account_id"],
            [
                "transactions.id",
                "transactions.user_id",
                "transactions.portfolio_id",
                "transactions.account_id",
            ],
            ondelete="RESTRICT",
            name="fk_transactions_reversal_owner",
        ),
        CheckConstraint("fx_rate_to_base > 0", name="positive_fx_rate"),
        CheckConstraint("status IN ('posted')", name="posted_status_only"),
        CheckConstraint(
            "txn_type IN ("
            "'BUY','SELL','DEPOSIT','WITHDRAWAL','DIVIDEND','INTEREST','FEES','TAX',"
            "'SPLIT','BONUS','MERGER','REINVESTMENT','TRANSFER_IN','TRANSFER_OUT',"
            "'ADJUSTMENT','REVERSAL')",
            name="valid_txn_type",
        ),
        CheckConstraint(
            "source_type IN ("
            "'manual','groww_csv','groww_xlsx','cas_cams','cas_kfintech',"
            "'cas_nsdl_cdsl','generic_csv','broker_sync','corporate_action',"
            "'system_reversal','adjustment')",
            name="valid_source_type",
        ),
        CheckConstraint(
            "char_length(currency) = 3 AND currency = upper(currency) "
            "AND char_length(base_currency) = 3 AND base_currency = upper(base_currency)",
            name="currencies_iso3",
        ),
        CheckConstraint(
            "(txn_type = 'REVERSAL' AND is_reversal = true AND reverses_txn_id IS NOT NULL "
            "AND notes IS NOT NULL AND length(btrim(notes)) > 0) "
            "OR (txn_type <> 'REVERSAL' AND is_reversal = false AND reverses_txn_id IS NULL)",
            name="bidirectional_reversal_invariant",
        ),
        CheckConstraint(
            "settlement_status IN ('CONFIRMED', 'INFERRED_CALENDAR', 'UNCONFIRMED')",
            name="valid_settlement_status",
        ),
        CheckConstraint(
            "(settlement_status = 'UNCONFIRMED' AND settlement_date IS NULL) "
            "OR (settlement_status IN ('CONFIRMED', 'INFERRED_CALENDAR') "
            "AND settlement_date IS NOT NULL AND settlement_date >= trade_date)",
            name="bidirectional_settlement_invariant",
        ),
        CheckConstraint(
            "txn_type != 'ADJUSTMENT' OR (notes IS NOT NULL AND length(btrim(notes)) > 0)",
            name="adjustment_requires_notes",
        ),
        CheckConstraint(
            "import_record_id IS NULL OR import_id IS NOT NULL",
            name="import_record_requires_import",
        ),
        CheckConstraint(
            "corporate_action_application_id IS NULL OR corporate_action_id IS NOT NULL",
            name="ca_app_requires_ca",
        ),
        CheckConstraint(
            "gross_amount >= 0 AND total_fees >= 0 AND total_taxes >= 0 "
            "AND total_fees_base >= 0 AND total_taxes_base >= 0",
            name="non_negative_header_amounts",
        ),
        CheckConstraint("char_length(dedup_hash) = 64", name="dedup_hash_sha256"),
        Index("ix_transactions_portfolio_date", "portfolio_id", "trade_date", "sequence_no"),
        Index("ix_transactions_account_date", "account_id", "trade_date"),
        Index("ix_transactions_account_settle", "account_id", "settlement_status", "settlement_date"),
        Index("ix_transactions_user_type", "user_id", "txn_type", "trade_date"),
        Index(
            "ix_transactions_correlation",
            "correlation_id",
            postgresql_where=text("correlation_id IS NOT NULL"),
        ),
        Index(
            "ix_transactions_import",
            "import_id",
            postgresql_where=text("import_id IS NOT NULL"),
        ),
        Index(
            "ix_transactions_ca_app",
            "corporate_action_application_id",
            postgresql_where=text("corporate_action_application_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    portfolio_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    account_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    txn_type: Mapped[str] = mapped_column(String(24), nullable=False)
    txn_subtype: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="posted")
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    settlement_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    settlement_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="UNCONFIRMED"
    )
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sequence_no: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    fx_rate_to_base: Mapped[Decimal] = mapped_column(
        Numeric(20, 10), nullable=False, default=Decimal("1")
    )
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    gross_amount: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    total_fees: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    total_taxes: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    total_fees_base: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    total_taxes_base: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    net_amount: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    is_external_cash_flow: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    source_type: Mapped[str] = mapped_column(String(24), nullable=False)
    import_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    import_record_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    corporate_action_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("corporate_actions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    corporate_action_application_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    external_ref_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    correlation_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    reverses_txn_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    is_reversal: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    dedup_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_txid: Mapped[str] = mapped_column(
        XID8(),
        nullable=False,
        server_default=text("pg_current_xact_id()"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )


class TransactionEntry(Base):
    """Immutable double-entry journal leg (sealed to parent ``created_txid``)."""

    __tablename__ = "transaction_entries"
    __table_args__ = (
        UniqueConstraint("transaction_id", "line_no", name="txn_line_no"),
        UniqueConstraint("id", "transaction_id", name="id_txn_id"),
        CheckConstraint(
            "entry_account_type IN ("
            "'CASH', 'ASSET_POSITION', 'COST_BASIS_CLEARING', 'EXTERNAL_CAPITAL', "
            "'INCOME_DIVIDEND', 'INCOME_INTEREST', 'EXPENSE_FEE', 'EXPENSE_TAX', "
            "'REALIZED_GAIN_LOSS', 'FX_GAIN_LOSS', 'CORPORATE_ACTION_CLEARING', "
            "'ADJUSTMENT_SUSPENSE')",
            name="valid_entry_account_type",
        ),
        CheckConstraint("direction IN ('DEBIT', 'CREDIT')", name="valid_direction"),
        CheckConstraint(
            "amount >= 0 AND base_amount >= 0 AND quantity >= 0",
            name="non_negative_amounts_and_qty",
        ),
        CheckConstraint(
            "capitalized_fee_amount >= 0 AND capitalized_fee_base_amount >= 0 "
            "AND capitalized_fee_amount <= amount AND capitalized_fee_base_amount <= base_amount",
            name="valid_capitalized_fee_bounds",
        ),
        CheckConstraint(
            "entry_account_type = 'ASSET_POSITION' "
            "OR (capitalized_fee_amount = 0 AND capitalized_fee_base_amount = 0)",
            name="capitalized_fee_asset_only",
        ),
        CheckConstraint("fx_rate_to_base > 0", name="positive_fx_rate"),
        CheckConstraint("line_no >= 1", name="positive_line_no"),
        CheckConstraint(
            "entry_account_type != 'ASSET_POSITION' OR instrument_id IS NOT NULL",
            name="asset_entry_requires_instrument",
        ),
        CheckConstraint(
            "char_length(currency) = 3 AND currency = upper(currency) "
            "AND char_length(base_currency) = 3 AND base_currency = upper(base_currency)",
            name="currencies_iso3",
        ),
        Index("ix_txn_entries_txn", "transaction_id"),
        Index(
            "ix_txn_entries_instrument",
            "instrument_id",
            "created_at",
            postgresql_where=text("instrument_id IS NOT NULL"),
        ),
        Index("ix_txn_entries_account_type", "entry_account_type"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    transaction_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    line_no: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    entry_account_type: Mapped[str] = mapped_column(String(24), nullable=False)
    instrument_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("financial_instruments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    direction: Mapped[str] = mapped_column(String(6), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(
        Numeric(28, 12), nullable=False, default=Decimal("0")
    )
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    capitalized_fee_amount: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    capitalized_fee_base_amount: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    fx_rate_to_base: Mapped[Decimal] = mapped_column(
        Numeric(20, 10), nullable=False, default=Decimal("1")
    )
    base_amount: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    memo: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )


class TransactionFee(Base):
    """Itemized fee/tax/gas record bound to a journal entry (sealed to parent ``created_txid``)."""

    __tablename__ = "transaction_fees"
    __table_args__ = (
        UniqueConstraint("id", "transaction_id", name="id_txn_id"),
        UniqueConstraint("reverses_fee_id", name="unique_fee_reversal_target"),
        ForeignKeyConstraint(
            ["journal_entry_id", "transaction_id"],
            ["transaction_entries.id", "transaction_entries.transaction_id"],
            ondelete="RESTRICT",
            name="fk_txn_fees_journal_entry_same_txn",
        ),
        CheckConstraint(
            "fee_type IN ("
            "'BROKERAGE', 'STT', 'EXCHANGE_TXN_FEE', 'SEBI_FEE', 'STAMP_DUTY', 'GST', "
            "'DP_CHARGE', 'EXIT_LOAD', 'NETWORK_GAS_FEE', 'TDS', 'FOREIGN_WITHHOLDING_TAX', "
            "'SECURITIES_TAX', 'CLEARING_FEE', 'FX_SPREAD', 'OTHER_FEE', 'OTHER_TAX')",
            name="valid_fee_type",
        ),
        CheckConstraint(
            "amount >= 0 AND base_amount >= 0 AND fx_rate_to_base > 0",
            name="non_negative_fee_amounts",
        ),
        CheckConstraint(
            "(fee_instrument_id IS NULL AND fee_instrument_qty IS NULL) "
            "OR (fee_instrument_id IS NOT NULL AND fee_instrument_qty > 0)",
            name="fee_instrument_qty_pair",
        ),
        CheckConstraint(
            "char_length(currency) = 3 AND currency = upper(currency) "
            "AND char_length(base_currency) = 3 AND base_currency = upper(base_currency)",
            name="currencies_iso3",
        ),
        Index("ix_txn_fees_txn", "transaction_id"),
        Index("ix_txn_fees_entry", "journal_entry_id"),
        Index("ix_txn_fees_type", "fee_type", "is_tax"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    transaction_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    journal_entry_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    reverses_fee_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("transaction_fees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    fee_type: Mapped[str] = mapped_column(String(32), nullable=False)
    is_tax: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    capitalized_in_cost: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    fx_rate_to_base: Mapped[Decimal] = mapped_column(
        Numeric(20, 10), nullable=False, default=Decimal("1")
    )
    base_amount: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    fee_instrument_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("financial_instruments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    fee_instrument_qty: Mapped[Decimal | None] = mapped_column(Numeric(28, 12), nullable=True)
    notes: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )


class CorporateAction(Base, UtcTimestampMixin):
    """Global issuer/instrument event catalog (locked ``FOR SHARE`` during apply)."""

    __tablename__ = "corporate_actions"
    __table_args__ = (
        UniqueConstraint(
            "instrument_id", "action_type", "ex_date", "external_event_key", name="event_key"
        ),
        CheckConstraint(
            "action_type IN ("
            "'SPLIT', 'REVERSE_SPLIT', 'BONUS', 'DIVIDEND', 'DIVIDEND_REINVEST', "
            "'MERGER', 'DEMERGER', 'RIGHTS_ISSUE', 'SYMBOL_CHANGE', 'ISIN_CHANGE')",
            name="valid_action_type",
        ),
        CheckConstraint(
            "event_status IN ('announced', 'verified', 'cancelled', 'superseded')",
            name="valid_event_status",
        ),
        CheckConstraint(
            "source_type IN ('provider_feed', 'exchange_filing', 'manual', 'cas_inferred')",
            name="valid_source_type",
        ),
        CheckConstraint("event_version >= 1", name="positive_event_version"),
        CheckConstraint("ratio_numerator IS NULL OR ratio_numerator > 0", name="positive_ratio_num"),
        CheckConstraint(
            "ratio_denominator IS NULL OR ratio_denominator > 0", name="positive_ratio_den"
        ),
        CheckConstraint(
            "cost_allocation_ratio IS NULL "
            "OR (cost_allocation_ratio >= 0 AND cost_allocation_ratio <= 1)",
            name="valid_cost_alloc_ratio",
        ),
        CheckConstraint(
            "currency IS NULL OR (char_length(currency) = 3 AND currency = upper(currency))",
            name="currency_iso3",
        ),
        Index("ix_corp_actions_instrument_ex", "instrument_id", "ex_date"),
        Index("ix_corp_actions_event_status", "event_status", "ex_date"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("financial_instruments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    target_instrument_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("financial_instruments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    action_type: Mapped[str] = mapped_column(String(24), nullable=False)
    announcement_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    ex_date: Mapped[date] = mapped_column(Date, nullable=False)
    record_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    allotment_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    pay_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    ratio_numerator: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    ratio_denominator: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    cost_allocation_ratio: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    cash_per_unit: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    issue_price_per_unit: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    cash_in_lieu_policy: Mapped[str] = mapped_column(
        String(24), nullable=False, default="book_cash"
    )
    source_type: Mapped[str] = mapped_column(String(24), nullable=False)
    provider_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("data_providers.id", ondelete="SET NULL"),
        nullable=True,
    )
    external_event_key: Mapped[str] = mapped_column(String(120), nullable=False)
    event_status: Mapped[str] = mapped_column(String(20), nullable=False, default="announced")
    event_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class CorporateActionApplication(Base, UtcTimestampMixin):
    """Per-account application lifecycle for a global ``CorporateAction`` event."""

    __tablename__ = "corporate_action_applications"
    __table_args__ = (
        UniqueConstraint("corporate_action_id", "account_id", "application_seq", name="ca_acct_seq"),
        UniqueConstraint(
            "id",
            "user_id",
            "portfolio_id",
            name="uq_ca_apps_id_owner",
        ),
        UniqueConstraint(
            "id",
            "corporate_action_id",
            "user_id",
            "portfolio_id",
            "account_id",
            name="id_ca_user_port_acct",
        ),
        ForeignKeyConstraint(
            ["account_id", "user_id", "portfolio_id"],
            ["accounts.id", "accounts.user_id", "accounts.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_ca_app_account_owner",
        ),
        ForeignKeyConstraint(
            ["matched_external_txn_id", "user_id", "portfolio_id", "account_id"],
            [
                "transactions.id",
                "transactions.user_id",
                "transactions.portfolio_id",
                "transactions.account_id",
            ],
            ondelete="RESTRICT",
            name="fk_ca_app_matched_txn_owner",
        ),
        ForeignKeyConstraint(
            ["reversal_txn_id", "user_id", "portfolio_id", "account_id"],
            [
                "transactions.id",
                "transactions.user_id",
                "transactions.portfolio_id",
                "transactions.account_id",
            ],
            ondelete="RESTRICT",
            name="fk_ca_app_reversal_txn_owner",
        ),
        CheckConstraint("application_seq >= 1 AND attempt_count >= 0", name="valid_seq_attempts"),
        CheckConstraint(
            "application_status IN ("
            "'PENDING', 'PREVIEWED', 'APPROVED', 'APPLIED', "
            "'SKIPPED_DUPLICATE', 'SKIPPED_INELIGIBLE', 'FAILED', 'REVERSED')",
            name="valid_app_status",
        ),
        CheckConstraint(
            "duplicate_check_status IN ("
            "'NOT_CHECKED', 'NO_MATCH', 'MATCHED_EXTERNAL_TXN', 'AMBIGUOUS_REVIEW')",
            name="valid_dup_check_status",
        ),
        CheckConstraint(
            "application_status <> 'APPLIED' OR applied_at IS NOT NULL",
            name="applied_requires_timestamp",
        ),
        CheckConstraint(
            "application_status <> 'REVERSED' OR reversed_at IS NOT NULL",
            name="reversed_requires_timestamp",
        ),
        CheckConstraint(
            "duplicate_check_status <> 'MATCHED_EXTERNAL_TXN' OR matched_external_txn_id IS NOT NULL",
            name="matched_dup_requires_txn",
        ),
        CheckConstraint("char_length(idempotency_key) = 64", name="idempotency_key_sha256"),
        Index(
            "uq_ca_app_one_active",
            "corporate_action_id",
            "account_id",
            unique=True,
            postgresql_where=text("application_status NOT IN ('REVERSED', 'FAILED')"),
        ),
        Index("ix_ca_app_user_status", "user_id", "portfolio_id", "application_status"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    corporate_action_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("corporate_actions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    portfolio_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    account_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    application_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    application_status: Mapped[str] = mapped_column(String(24), nullable=False, default="PENDING")
    eligible_quantity: Mapped[Decimal | None] = mapped_column(Numeric(28, 12), nullable=True)
    calculated_new_qty: Mapped[Decimal | None] = mapped_column(Numeric(28, 12), nullable=True)
    fractional_qty_residual: Mapped[Decimal | None] = mapped_column(Numeric(28, 12), nullable=True)
    cash_in_lieu_expected: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    duplicate_check_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="NOT_CHECKED"
    )
    matched_external_txn_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    preview_snapshot_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    preview_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    corporate_action_event_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    corporate_action_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    approved_by_user_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    reversal_correlation_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    reversal_txn_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DividendRecord(Base):
    """Immutable structured dividend / IDCW distribution record linked 1:1 to a transaction."""

    __tablename__ = "dividend_records"
    __table_args__ = (
        UniqueConstraint("transaction_id", name="unique_txn"),
        ForeignKeyConstraint(
            ["account_id", "user_id", "portfolio_id"],
            ["accounts.id", "accounts.user_id", "accounts.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_dividend_records_account_owner",
        ),
        ForeignKeyConstraint(
            ["transaction_id", "user_id", "portfolio_id", "account_id"],
            [
                "transactions.id",
                "transactions.user_id",
                "transactions.portfolio_id",
                "transactions.account_id",
            ],
            ondelete="RESTRICT",
            name="fk_dividend_records_txn_owner",
        ),
        CheckConstraint(
            "dividend_type IN ("
            "'CASH_DIVIDEND', 'INTERIM', 'FINAL', 'SPECIAL', "
            "'IDCW_PAYOUT', 'IDCW_REINVEST', 'DRIP', 'INTEREST_DIST')",
            name="valid_dividend_type",
        ),
        CheckConstraint(
            "gross_amount >= 0 AND tax_withheld >= 0 AND net_amount >= 0 "
            "AND net_amount = gross_amount - tax_withheld",
            name="valid_dividend_amounts",
        ),
        CheckConstraint("fx_rate_to_base > 0", name="positive_fx_rate"),
        CheckConstraint(
            "char_length(currency) = 3 AND currency = upper(currency) "
            "AND char_length(base_currency) = 3 AND base_currency = upper(base_currency)",
            name="currencies_iso3",
        ),
        Index("ix_dividend_records_portfolio_pay", "portfolio_id", "pay_date"),
        Index("ix_dividend_records_instrument", "instrument_id", "pay_date"),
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
    corporate_action_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("corporate_actions.id", ondelete="SET NULL"),
        nullable=True,
    )
    transaction_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    dividend_type: Mapped[str] = mapped_column(String(24), nullable=False)
    ex_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    record_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    pay_date: Mapped[date] = mapped_column(Date, nullable=False)
    eligible_quantity: Mapped[Decimal | None] = mapped_column(Numeric(28, 12), nullable=True)
    rate_per_unit: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    gross_amount: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    tax_withheld: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), nullable=False, default=Decimal("0")
    )
    net_amount: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    fx_rate_to_base: Mapped[Decimal] = mapped_column(
        Numeric(20, 10), nullable=False, default=Decimal("1")
    )
    net_amount_base: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    reinvested_units: Mapped[Decimal | None] = mapped_column(Numeric(28, 12), nullable=True)
    reinvested_nav: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
