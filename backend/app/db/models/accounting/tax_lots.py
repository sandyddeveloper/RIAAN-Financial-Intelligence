"""Derived FIFO tax-lot, disposal, and rebuild-audit ORM models (Phase A1.1 Rev 1)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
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
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UtcTimestampMixin


class TaxLotRebuildRun(Base, UtcTimestampMixin):
    """Audit record for each deterministic FIFO tax-lot projection rebuild."""

    __tablename__ = "tax_lot_rebuild_runs"
    __table_args__ = (
        UniqueConstraint(
            "id", "user_id", "portfolio_id", name="uq_tax_lot_rebuild_runs_id_owner"
        ),
        ForeignKeyConstraint(
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_tax_lot_rebuild_runs_portfolio_owner",
        ),
        CheckConstraint(
            "status IN ('RUNNING', 'COMPLETED', 'FAILED')",
            name="ck_tax_lot_rebuild_runs_valid_status",
        ),
        CheckConstraint("lot_count >= 0", name="ck_tax_lot_rebuild_runs_non_neg_lots"),
        CheckConstraint("disposal_count >= 0", name="ck_tax_lot_rebuild_runs_non_neg_disposals"),
        Index("ix_tax_lot_rebuild_runs_portfolio", "user_id", "portfolio_id", "computed_at"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    portfolio_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    tax_rule_version: Mapped[str] = mapped_column(String(32), nullable=False)
    jurisdiction: Mapped[str] = mapped_column(String(8), nullable=False, default="IN")
    trigger_reason: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    lot_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    disposal_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class TaxLot(Base, UtcTimestampMixin):
    """Derived FIFO tax lot per (account_id, folio_key, instrument_id)."""

    __tablename__ = "tax_lots"
    __table_args__ = (
        UniqueConstraint("id", "user_id", "portfolio_id", name="uq_tax_lots_id_owner"),
        ForeignKeyConstraint(
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_tax_lots_portfolio_owner",
        ),
        ForeignKeyConstraint(
            ["account_id", "user_id", "portfolio_id"],
            ["accounts.id", "accounts.user_id", "accounts.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_tax_lots_account_owner",
        ),
        ForeignKeyConstraint(
            ["opening_txn_id", "user_id", "portfolio_id"],
            ["transactions.id", "transactions.user_id", "transactions.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_tax_lots_opening_txn_owner",
        ),
        ForeignKeyConstraint(
            ["source_ca_app_id", "user_id", "portfolio_id"],
            [
                "corporate_action_applications.id",
                "corporate_action_applications.user_id",
                "corporate_action_applications.portfolio_id",
            ],
            ondelete="RESTRICT",
            name="fk_tax_lots_ca_app_owner",
        ),
        ForeignKeyConstraint(
            ["rebuild_run_id", "user_id", "portfolio_id"],
            [
                "tax_lot_rebuild_runs.id",
                "tax_lot_rebuild_runs.user_id",
                "tax_lot_rebuild_runs.portfolio_id",
            ],
            ondelete="RESTRICT",
            name="fk_tax_lots_rebuild_run_owner",
        ),
        CheckConstraint(
            "lot_origin IN ("
            "'BUY', 'BONUS', 'SPLIT', 'DEMERGER', 'REINVESTMENT', "
            "'TRANSFER_IN', 'RIGHTS', 'MERGER')",
            name="ck_tax_lots_valid_origin",
        ),
        CheckConstraint("original_qty > 0", name="ck_tax_lots_pos_orig_qty"),
        CheckConstraint(
            "remaining_qty >= 0 AND remaining_qty <= original_qty",
            name="ck_tax_lots_valid_rem_qty",
        ),
        CheckConstraint("unit_cost_native >= 0", name="ck_tax_lots_non_neg_cost_native"),
        CheckConstraint("unit_cost_base >= 0", name="ck_tax_lots_non_neg_cost_base"),
        CheckConstraint(
            "fmv_2018_01_31_base IS NULL OR fmv_2018_01_31_base >= 0",
            name="ck_tax_lots_non_neg_fmv",
        ),
        CheckConstraint(
            "opening_txn_id IS NOT NULL OR source_ca_app_id IS NOT NULL",
            name="ck_tax_lots_source_present",
        ),
        Index(
            "ix_tax_lots_fifo_lookup",
            "portfolio_id",
            "account_id",
            "folio_key",
            "instrument_id",
            "is_closed",
            "acquired_date",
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
    folio_key: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("financial_instruments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    opening_txn_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    source_ca_app_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    rebuild_run_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    lot_origin: Mapped[str] = mapped_column(String(24), nullable=False)
    acquired_date: Mapped[date] = mapped_column(Date, nullable=False)
    holding_period_start_date: Mapped[date] = mapped_column(Date, nullable=False)
    original_qty: Mapped[Decimal] = mapped_column(Numeric(28, 12), nullable=False)
    remaining_qty: Mapped[Decimal] = mapped_column(Numeric(28, 12), nullable=False)
    unit_cost_native: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    unit_cost_base: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    fmv_2018_01_31_base: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    sec_112a_eligible: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    sec_112a_provenance: Mapped[str | None] = mapped_column(Text, nullable=True)
    tax_rule_version: Mapped[str] = mapped_column(String(32), nullable=False)
    jurisdiction: Mapped[str] = mapped_column(String(8), nullable=False, default="IN")
    is_closed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class TaxLotDisposal(Base, UtcTimestampMixin):
    """Derived FIFO lot disposal record with Indian STCG/LTCG/VDA classification."""

    __tablename__ = "tax_lot_disposals"
    __table_args__ = (
        ForeignKeyConstraint(
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_tax_lot_disposals_portfolio_owner",
        ),
        ForeignKeyConstraint(
            ["tax_lot_id", "user_id", "portfolio_id"],
            ["tax_lots.id", "tax_lots.user_id", "tax_lots.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_tax_lot_disposals_lot_owner",
        ),
        ForeignKeyConstraint(
            ["disposal_txn_id", "user_id", "portfolio_id"],
            ["transactions.id", "transactions.user_id", "transactions.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_tax_lot_disposals_txn_owner",
        ),
        ForeignKeyConstraint(
            ["source_ca_app_id", "user_id", "portfolio_id"],
            [
                "corporate_action_applications.id",
                "corporate_action_applications.user_id",
                "corporate_action_applications.portfolio_id",
            ],
            ondelete="RESTRICT",
            name="fk_tax_lot_disposals_ca_app_owner",
        ),
        ForeignKeyConstraint(
            ["rebuild_run_id", "user_id", "portfolio_id"],
            [
                "tax_lot_rebuild_runs.id",
                "tax_lot_rebuild_runs.user_id",
                "tax_lot_rebuild_runs.portfolio_id",
            ],
            ondelete="RESTRICT",
            name="fk_tax_lot_disposals_rebuild_run_owner",
        ),
        CheckConstraint("disposed_qty > 0", name="ck_tax_lot_disposals_pos_qty"),
        CheckConstraint("cost_basis_base >= 0", name="ck_tax_lot_disposals_non_neg_cost"),
        CheckConstraint("holding_days >= 0", name="ck_tax_lot_disposals_non_neg_days"),
        CheckConstraint(
            "term_classification IN ('STCG', 'LTCG', 'VDA_FLAT', 'UNKNOWN')",
            name="ck_tax_lot_disposals_valid_term",
        ),
        CheckConstraint(
            "disposal_txn_id IS NOT NULL OR source_ca_app_id IS NOT NULL",
            name="ck_tax_lot_disposals_source_present",
        ),
        Index(
            "ix_tax_lot_disposals_portfolio_date",
            "user_id",
            "portfolio_id",
            "disposed_date",
            "term_classification",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    portfolio_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    tax_lot_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    disposal_txn_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    source_ca_app_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    rebuild_run_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    disposed_date: Mapped[date] = mapped_column(Date, nullable=False)
    disposed_qty: Mapped[Decimal] = mapped_column(Numeric(28, 12), nullable=False)
    proceeds_base: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    cost_basis_base: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    realized_gain_base: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    holding_days: Mapped[int] = mapped_column(Integer, nullable=False)
    term_classification: Mapped[str] = mapped_column(String(16), nullable=False)
    tax_rule_version: Mapped[str] = mapped_column(String(32), nullable=False)
    jurisdiction: Mapped[str] = mapped_column(String(8), nullable=False, default="IN")
    grandfathering_applied: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class TaxLotEvidence(Base, UtcTimestampMixin):
    """Durable Sec 112A eligibility & FMV provenance persisted per acquisition txn."""

    __tablename__ = "tax_lot_evidence"
    __table_args__ = (
        UniqueConstraint("portfolio_id", "opening_txn_id", name="uq_tax_lot_evidence_port_txn"),
        ForeignKeyConstraint(
            ["portfolio_id", "user_id"],
            ["portfolios.id", "portfolios.user_id"],
            ondelete="RESTRICT",
            name="fk_tax_lot_evidence_portfolio_owner",
        ),
        ForeignKeyConstraint(
            ["opening_txn_id", "user_id", "portfolio_id"],
            ["transactions.id", "transactions.user_id", "transactions.portfolio_id"],
            ondelete="RESTRICT",
            name="fk_tax_lot_evidence_txn_owner",
        ),
        CheckConstraint(
            "fmv_2018_01_31_base IS NULL OR fmv_2018_01_31_base >= 0",
            name="ck_tax_lot_evidence_non_neg_fmv",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    portfolio_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    opening_txn_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    sec_112a_eligible: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    fmv_2018_01_31_base: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    provenance_note: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_source: Mapped[str] = mapped_column(
        String(64), nullable=False, default="manual_confirmation"
    )
