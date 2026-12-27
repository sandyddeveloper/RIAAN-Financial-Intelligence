"""Portfolio accounting core schema (Task 3.2 Phase 1 — Rev 4 approved blueprint).

Creates the 19 core accounting tables (tax_lots / tax_lot_disposals remain deferred
to Task 7), seeds the 8 ``asset_categories`` rows, leaves all 7 Task 2 foundation
tables completely untouched, and installs PostgreSQL 16 triggers enforcing:
- ``riaan_round_half_even_6`` (exact banker's rounding matching Python Decimal)
- ``trg_transactions_force_txid`` (unforgeable ``xid8`` posting seal)
- ``trg_txn_entries_sealed`` & ``trg_txn_fees_sealed`` (blocks late post-commit INSERTs)
- ``trg_*_immutable`` (blocks UPDATE/DELETE on ledger & dividend tables)
- ``trg_accounts_broker_owner`` & ``trg_external_imports_broker_owner``
- ``trg_corporate_actions_bump_version`` (monotonic version + applied-event edit lock)
- ``trg_txn_entries_balanced`` (deferred double-entry balance trigger)
- ``trg_txn_fees_reconcile`` (deferred 7-rule aggregate fee/journal/gas/reversal trigger)

Revision ID: 0002_accounting_core
Revises: 0001_initial_foundation
Create Date: 2026-12-27 06:42:00+00:00
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Sequence, Union
from uuid import uuid4

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_accounting_core"
down_revision: Union[str, None] = "0001_initial_foundation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


class _XID8(sa.types.UserDefinedType):
    cache_ok = True

    def get_col_spec(self, **_kw: object) -> str:
        return "xid8"


_SEED_ASSET_CATEGORIES = [
    ("IN_EQUITY", "Indian Equities", "equity", False, 0, "market_close", 48, "fifo", "weighted_average", 1),
    ("GLOBAL_EQUITY", "Global Equities", "equity", True, 8, "market_close", 48, "fifo", "weighted_average", 1),
    ("IN_MUTUAL_FUND", "Indian Mutual Funds", "mutual_fund", True, 4, "nav_eod", 48, "fifo", "weighted_average", 1),
    ("GLOBAL_MUTUAL_FUND", "International Mutual Funds", "mutual_fund", True, 6, "nav_eod", 168, "fifo", "weighted_average", 2),
    ("ETF_IN", "Indian ETFs", "etf", False, 0, "market_close", 48, "fifo", "weighted_average", 1),
    ("ETF_GLOBAL", "Global ETFs", "etf", True, 8, "market_close", 48, "fifo", "weighted_average", 1),
    ("CRYPTO", "Cryptocurrency", "crypto", True, 12, "spot_24x7", 6, "fifo", "weighted_average", 0),
    ("CASH", "Cash & Cash Equivalents", "cash", True, 6, "par_value", 24, "fifo", "weighted_average", 0),
]


_SQL_FUNCTIONS = [
    # 1. Exact IEEE ROUND_HALF_EVEN to 6 decimal places (matches Python Decimal).
    """
    CREATE OR REPLACE FUNCTION riaan_round_half_even_6(val NUMERIC)
    RETURNS NUMERIC
    LANGUAGE plpgsql
    IMMUTABLE
    STRICT
    AS $$
    DECLARE
        scaled NUMERIC := val * 1000000;
        truncated NUMERIC := trunc(scaled);
        frac NUMERIC := abs(scaled - truncated);
        res NUMERIC;
    BEGIN
        IF frac < 0.5 THEN
            res := truncated / 1000000;
        ELSIF frac > 0.5 THEN
            res := (truncated + sign(scaled)) / 1000000;
        ELSE
            IF mod(abs(truncated), 2) = 0 THEN
                res := truncated / 1000000;
            ELSE
                res := (truncated + sign(scaled)) / 1000000;
            END IF;
        END IF;
        RETURN res::NUMERIC(24, 6);
    END;
    $$;
    """,
    # 2. Unconditionally force transactions.created_txid to current PG 64-bit xid8.
    """
    CREATE OR REPLACE FUNCTION riaan_force_created_txid()
    RETURNS TRIGGER
    LANGUAGE plpgsql
    AS $$
    BEGIN
        NEW.created_txid := pg_current_xact_id();
        RETURN NEW;
    END;
    $$;
    """,
    # 3. Block UPDATE/DELETE on immutable accounting tables.
    """
    CREATE OR REPLACE FUNCTION riaan_reject_ledger_mutation()
    RETURNS TRIGGER
    LANGUAGE plpgsql
    AS $$
    BEGIN
        RAISE EXCEPTION 'Table % is immutable; use a REVERSAL transaction instead of %.', TG_TABLE_NAME, TG_OP;
    END;
    $$;
    """,
    # 4. Closed posting boundary: block late child INSERTs after parent tx commits.
    """
    CREATE OR REPLACE FUNCTION riaan_enforce_child_sealed()
    RETURNS TRIGGER
    LANGUAGE plpgsql
    AS $$
    DECLARE
        v_txid xid8;
    BEGIN
        SELECT created_txid INTO v_txid FROM transactions WHERE id = NEW.transaction_id;
        IF v_txid IS NULL THEN
            RAISE EXCEPTION 'Parent transaction % not found for % insert.', NEW.transaction_id, TG_TABLE_NAME;
        END IF;
        IF v_txid <> pg_current_xact_id() THEN
            RAISE EXCEPTION 'Transaction % is sealed (closed posting boundary); late INSERT into % is forbidden.', NEW.transaction_id, TG_TABLE_NAME;
        END IF;
        RETURN NEW;
    END;
    $$;
    """,
    # 5. Enforce same-user ownership for broker_connection_id without altering foundation DDL.
    """
    CREATE OR REPLACE FUNCTION riaan_check_broker_conn_owner()
    RETURNS TRIGGER
    LANGUAGE plpgsql
    AS $$
    DECLARE
        v_owner UUID;
    BEGIN
        IF NEW.broker_connection_id IS NULL THEN
            RETURN NEW;
        END IF;
        SELECT user_id INTO v_owner FROM broker_connections WHERE id = NEW.broker_connection_id;
        IF v_owner IS NULL OR v_owner <> NEW.user_id THEN
            RAISE EXCEPTION 'Cross-user broker_connection_id % is forbidden for user % on table %.', NEW.broker_connection_id, NEW.user_id, TG_TABLE_NAME;
        END IF;
        RETURN NEW;
    END;
    $$;
    """,
    # 6. Corporate-action event_version monotonic bump + applied-event edit protection.
    """
    CREATE OR REPLACE FUNCTION riaan_bump_ca_event_version()
    RETURNS TRIGGER
    LANGUAGE plpgsql
    AS $$
    DECLARE
        v_has_applied BOOLEAN;
        v_economic_changed BOOLEAN;
    BEGIN
        v_economic_changed :=
            NEW.instrument_id IS DISTINCT FROM OLD.instrument_id
            OR NEW.target_instrument_id IS DISTINCT FROM OLD.target_instrument_id
            OR NEW.action_type IS DISTINCT FROM OLD.action_type
            OR NEW.announcement_date IS DISTINCT FROM OLD.announcement_date
            OR NEW.ex_date IS DISTINCT FROM OLD.ex_date
            OR NEW.record_date IS DISTINCT FROM OLD.record_date
            OR NEW.allotment_date IS DISTINCT FROM OLD.allotment_date
            OR NEW.pay_date IS DISTINCT FROM OLD.pay_date
            OR NEW.ratio_numerator IS DISTINCT FROM OLD.ratio_numerator
            OR NEW.ratio_denominator IS DISTINCT FROM OLD.ratio_denominator
            OR NEW.cost_allocation_ratio IS DISTINCT FROM OLD.cost_allocation_ratio
            OR NEW.cash_per_unit IS DISTINCT FROM OLD.cash_per_unit
            OR NEW.currency IS DISTINCT FROM OLD.currency
            OR NEW.issue_price_per_unit IS DISTINCT FROM OLD.issue_price_per_unit
            OR NEW.cash_in_lieu_policy IS DISTINCT FROM OLD.cash_in_lieu_policy;

        IF v_economic_changed THEN
            SELECT EXISTS (
                SELECT 1 FROM corporate_action_applications
                WHERE corporate_action_id = OLD.id
                  AND application_status = 'APPLIED'
            ) INTO v_has_applied;
            IF v_has_applied THEN
                RAISE EXCEPTION 'Cannot edit economic parameters of corporate_action % after APPLIED applications exist; mark event_status=superseded and create a replacement event.', OLD.id;
            END IF;
        END IF;

        NEW.event_version := OLD.event_version + 1;
        NEW.updated_at := clock_timestamp();
        RETURN NEW;
    END;
    $$;
    """,
    # 7. Deferred double-entry balance trigger (fired after INSERT on transactions & entries).
    """
    CREATE OR REPLACE FUNCTION riaan_check_txn_balanced()
    RETURNS TRIGGER
    LANGUAGE plpgsql
    AS $$
    DECLARE
        v_txn_id UUID;
        v_txn_base_ccy TEXT;
        v_count INTEGER;
        v_mismatched_base_ccy TEXT;
        v_unbalanced_ccy TEXT;
        v_base_diff NUMERIC;
    BEGIN
        IF TG_TABLE_NAME = 'transactions' THEN
            v_txn_id := NEW.id;
        ELSE
            v_txn_id := NEW.transaction_id;
        END IF;

        SELECT base_currency INTO v_txn_base_ccy
        FROM transactions
        WHERE id = v_txn_id;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'Transaction % not found during balance check.', v_txn_id;
        END IF;

        SELECT COUNT(*) INTO v_count
        FROM transaction_entries
        WHERE transaction_id = v_txn_id;

        IF v_count < 2 THEN
            RAISE EXCEPTION 'Transaction % must have at least 2 journal entries (found %).', v_txn_id, v_count;
        END IF;

        SELECT base_currency INTO v_mismatched_base_ccy
        FROM transaction_entries
        WHERE transaction_id = v_txn_id
          AND base_currency IS DISTINCT FROM v_txn_base_ccy
        LIMIT 1;

        IF v_mismatched_base_ccy IS NOT NULL THEN
            RAISE EXCEPTION 'Transaction % has journal entry with base_currency % (expected %).',
                v_txn_id, v_mismatched_base_ccy, v_txn_base_ccy;
        END IF;

        SELECT currency INTO v_unbalanced_ccy
        FROM transaction_entries
        WHERE transaction_id = v_txn_id
        GROUP BY currency
        HAVING SUM(CASE WHEN direction = 'DEBIT' THEN amount ELSE -amount END) <> 0
        LIMIT 1;

        IF v_unbalanced_ccy IS NOT NULL THEN
            RAISE EXCEPTION 'Transaction % is unbalanced in currency %.', v_txn_id, v_unbalanced_ccy;
        END IF;

        SELECT SUM(CASE WHEN direction = 'DEBIT' THEN base_amount ELSE -base_amount END)
        INTO v_base_diff
        FROM transaction_entries
        WHERE transaction_id = v_txn_id;

        IF v_base_diff <> 0 THEN
            RAISE EXCEPTION 'Transaction % is unbalanced in base_currency (diff=%).', v_txn_id, v_base_diff;
        END IF;

        RETURN NULL;
    END;
    $$;
    """,
    # 8. Deferred 7-rule fee-journal reconciliation trigger.
    """
    CREATE OR REPLACE FUNCTION riaan_reconcile_txn_fees()
    RETURNS TRIGGER
    LANGUAGE plpgsql
    AS $$
    DECLARE
        v_txn_id UUID;
        v_txn RECORD;
        v_fee RECORD;
        v_entry RECORD;
        v_orig_fee RECORD;
        v_expected_type TEXT;
        v_expected_dir TEXT;
        v_fee_sum NUMERIC;
        v_fee_base_sum NUMERIC;
        v_total_fees_base NUMERIC;
        v_total_taxes_base NUMERIC;
        v_all_same_ccy BOOLEAN;
        v_expected_total_fees NUMERIC;
        v_expected_total_taxes NUMERIC;
        v_gas_leg_count INTEGER;
        v_rev_fee_count INTEGER;
        v_orig_fee_count INTEGER;
    BEGIN
        IF TG_TABLE_NAME = 'transactions' THEN
            v_txn_id := NEW.id;
        ELSE
            v_txn_id := NEW.transaction_id;
        END IF;

        SELECT * INTO v_txn FROM transactions WHERE id = v_txn_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Transaction % not found during fee reconciliation.', v_txn_id;
        END IF;

        -- Rule 1, 2, 6, and per-row Rule 7 checks on every fee row of this transaction.
        FOR v_fee IN SELECT * FROM transaction_fees WHERE transaction_id = v_txn_id LOOP
            SELECT * INTO v_entry
            FROM transaction_entries
            WHERE id = v_fee.journal_entry_id AND transaction_id = v_txn_id;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'Fee % links to missing/foreign journal_entry_id %.', v_fee.id, v_fee.journal_entry_id;
            END IF;

            -- Rule 1: Exact entry_account_type & direction classification.
            IF v_fee.capitalized_in_cost THEN
                v_expected_type := 'ASSET_POSITION';
            ELSIF v_fee.is_tax THEN
                v_expected_type := 'EXPENSE_TAX';
            ELSE
                v_expected_type := 'EXPENSE_FEE';
            END IF;

            IF v_entry.entry_account_type <> v_expected_type THEN
                RAISE EXCEPTION 'Fee % requires entry_account_type % (got %).', v_fee.id, v_expected_type, v_entry.entry_account_type;
            END IF;

            IF v_fee.capitalized_in_cost THEN
                v_expected_dir := CASE WHEN v_txn.is_reversal THEN 'CREDIT' ELSE 'DEBIT' END;
                IF v_entry.direction <> v_expected_dir THEN
                    RAISE EXCEPTION 'Capitalized fee % must link to % ASSET_POSITION leg (got %).', v_fee.id, v_expected_dir, v_entry.direction;
                END IF;
            END IF;

            -- Rule 2: Currency, base_currency, and exact ROUND_HALF_EVEN 6dp base_amount.
            IF v_fee.currency <> v_entry.currency OR v_fee.base_currency <> v_entry.base_currency THEN
                RAISE EXCEPTION 'Fee % currency mismatch with journal entry %.', v_fee.id, v_entry.id;
            END IF;

            IF v_fee.base_amount <> riaan_round_half_even_6(v_fee.amount * v_fee.fx_rate_to_base) THEN
                RAISE EXCEPTION 'Fee % base_amount % does not match round_half_even_6(amount * fx_rate_to_base) = %.',
                    v_fee.id, v_fee.base_amount, riaan_round_half_even_6(v_fee.amount * v_fee.fx_rate_to_base);
            END IF;

            -- Rule 6: Third-asset crypto gas fee must have a matching ASSET_POSITION disposal leg.
            IF v_fee.fee_instrument_id IS NOT NULL THEN
                v_expected_dir := CASE WHEN v_txn.is_reversal THEN 'DEBIT' ELSE 'CREDIT' END;
                SELECT COUNT(*) INTO v_gas_leg_count
                FROM transaction_entries
                WHERE transaction_id = v_txn_id
                  AND entry_account_type = 'ASSET_POSITION'
                  AND instrument_id = v_fee.fee_instrument_id
                  AND quantity = v_fee.fee_instrument_qty
                  AND direction = v_expected_dir;

                IF v_gas_leg_count < 1 THEN
                    RAISE EXCEPTION 'Crypto gas fee % requires matching % ASSET_POSITION leg for instrument % qty %.',
                        v_fee.id, v_expected_dir, v_fee.fee_instrument_id, v_fee.fee_instrument_qty;
                END IF;
            END IF;

            -- Rule 7 (per-row): Reversal mirror integrity.
            IF NOT v_txn.is_reversal THEN
                IF v_fee.reverses_fee_id IS NOT NULL THEN
                    RAISE EXCEPTION 'Non-reversal transaction % fee % must have NULL reverses_fee_id.', v_txn_id, v_fee.id;
                END IF;
            ELSE
                IF v_fee.reverses_fee_id IS NULL THEN
                    RAISE EXCEPTION 'Reversal transaction % fee % must specify reverses_fee_id.', v_txn_id, v_fee.id;
                END IF;
                SELECT * INTO v_orig_fee FROM transaction_fees WHERE id = v_fee.reverses_fee_id;
                IF NOT FOUND OR v_orig_fee.transaction_id <> v_txn.reverses_txn_id THEN
                    RAISE EXCEPTION 'Reversal fee % must reference an original fee belonging to reversed txn %.', v_fee.id, v_txn.reverses_txn_id;
                END IF;
                IF v_fee.fee_type IS DISTINCT FROM v_orig_fee.fee_type
                    OR v_fee.is_tax IS DISTINCT FROM v_orig_fee.is_tax
                    OR v_fee.capitalized_in_cost IS DISTINCT FROM v_orig_fee.capitalized_in_cost
                    OR v_fee.amount IS DISTINCT FROM v_orig_fee.amount
                    OR v_fee.currency IS DISTINCT FROM v_orig_fee.currency
                    OR v_fee.fx_rate_to_base IS DISTINCT FROM v_orig_fee.fx_rate_to_base
                    OR v_fee.base_amount IS DISTINCT FROM v_orig_fee.base_amount
                    OR v_fee.base_currency IS DISTINCT FROM v_orig_fee.base_currency
                    OR v_fee.fee_instrument_id IS DISTINCT FROM v_orig_fee.fee_instrument_id
                    OR v_fee.fee_instrument_qty IS DISTINCT FROM v_orig_fee.fee_instrument_qty
                THEN
                    RAISE EXCEPTION 'Reversal fee % attributes do not match original fee %.', v_fee.id, v_orig_fee.id;
                END IF;
            END IF;
        END LOOP;

        -- Rule 3 & 4: Aggregate sums grouped by journal_entry_id (no unitemized or partial mismatches).
        FOR v_entry IN
            SELECT * FROM transaction_entries WHERE transaction_id = v_txn_id
        LOOP
            IF v_entry.entry_account_type IN ('EXPENSE_FEE', 'EXPENSE_TAX') THEN
                SELECT COALESCE(SUM(amount), 0), COALESCE(SUM(base_amount), 0)
                INTO v_fee_sum, v_fee_base_sum
                FROM transaction_fees
                WHERE journal_entry_id = v_entry.id AND capitalized_in_cost = false;

                IF v_fee_sum <> v_entry.amount OR v_fee_base_sum <> v_entry.base_amount THEN
                    RAISE EXCEPTION 'Journal entry % (%) totals (% / base %) do not match linked fees (% / base %).',
                        v_entry.id, v_entry.entry_account_type, v_entry.amount, v_entry.base_amount, v_fee_sum, v_fee_base_sum;
                END IF;
            ELSIF v_entry.entry_account_type = 'ASSET_POSITION' THEN
                SELECT COALESCE(SUM(amount), 0), COALESCE(SUM(base_amount), 0)
                INTO v_fee_sum, v_fee_base_sum
                FROM transaction_fees
                WHERE journal_entry_id = v_entry.id AND capitalized_in_cost = true;

                IF v_fee_sum <> v_entry.capitalized_fee_amount OR v_fee_base_sum <> v_entry.capitalized_fee_base_amount THEN
                    RAISE EXCEPTION 'ASSET_POSITION entry % capitalized fee totals (% / base %) do not match linked capitalized fees (% / base %).',
                        v_entry.id, v_entry.capitalized_fee_amount, v_entry.capitalized_fee_base_amount, v_fee_sum, v_fee_base_sum;
                END IF;
            END IF;
        END LOOP;

        -- Rule 5: Header rollups (total_fees_base, total_taxes_base, total_fees, total_taxes).
        SELECT
            COALESCE(SUM(base_amount) FILTER (WHERE NOT is_tax), 0),
            COALESCE(SUM(base_amount) FILTER (WHERE is_tax), 0),
            COALESCE(BOOL_AND(currency = v_txn.currency), true)
        INTO v_total_fees_base, v_total_taxes_base, v_all_same_ccy
        FROM transaction_fees
        WHERE transaction_id = v_txn_id;

        IF v_txn.total_fees_base <> v_total_fees_base OR v_txn.total_taxes_base <> v_total_taxes_base THEN
            RAISE EXCEPTION 'Transaction % header base rollups (fees=% taxes=%) do not match fee sums (fees=% taxes=%).',
                v_txn_id, v_txn.total_fees_base, v_txn.total_taxes_base, v_total_fees_base, v_total_taxes_base;
        END IF;

        IF v_all_same_ccy THEN
            SELECT
                COALESCE(SUM(amount) FILTER (WHERE NOT is_tax), 0),
                COALESCE(SUM(amount) FILTER (WHERE is_tax), 0)
            INTO v_expected_total_fees, v_expected_total_taxes
            FROM transaction_fees
            WHERE transaction_id = v_txn_id;
        ELSE
            v_expected_total_fees := riaan_round_half_even_6(v_total_fees_base / v_txn.fx_rate_to_base);
            v_expected_total_taxes := riaan_round_half_even_6(v_total_taxes_base / v_txn.fx_rate_to_base);
        END IF;

        IF v_txn.total_fees <> v_expected_total_fees OR v_txn.total_taxes <> v_expected_total_taxes THEN
            RAISE EXCEPTION 'Transaction % header currency rollups (fees=% taxes=%) do not match expected (fees=% taxes=%).',
                v_txn_id, v_txn.total_fees, v_txn.total_taxes, v_expected_total_fees, v_expected_total_taxes;
        END IF;

        -- Rule 7 (count): Every original fee must be mirrored exactly once on reversal.
        IF v_txn.is_reversal THEN
            SELECT COUNT(*) INTO v_rev_fee_count FROM transaction_fees WHERE transaction_id = v_txn_id;
            SELECT COUNT(*) INTO v_orig_fee_count FROM transaction_fees WHERE transaction_id = v_txn.reverses_txn_id;
            IF v_rev_fee_count <> v_orig_fee_count THEN
                RAISE EXCEPTION 'Reversal transaction % mirrored % fees, but original txn % has % fees.',
                    v_txn_id, v_rev_fee_count, v_txn.reverses_txn_id, v_orig_fee_count;
            END IF;
        END IF;

        RETURN NULL;
    END;
    $$;
    """,
]


_SQL_TRIGGERS = [
    "CREATE TRIGGER trg_transactions_force_txid BEFORE INSERT ON transactions FOR EACH ROW EXECUTE FUNCTION riaan_force_created_txid();",
    "CREATE TRIGGER trg_transactions_immutable BEFORE UPDATE OR DELETE ON transactions FOR EACH ROW EXECUTE FUNCTION riaan_reject_ledger_mutation();",
    "CREATE TRIGGER trg_txn_entries_sealed BEFORE INSERT ON transaction_entries FOR EACH ROW EXECUTE FUNCTION riaan_enforce_child_sealed();",
    "CREATE TRIGGER trg_transaction_entries_immutable BEFORE UPDATE OR DELETE ON transaction_entries FOR EACH ROW EXECUTE FUNCTION riaan_reject_ledger_mutation();",
    "CREATE TRIGGER trg_txn_fees_sealed BEFORE INSERT ON transaction_fees FOR EACH ROW EXECUTE FUNCTION riaan_enforce_child_sealed();",
    "CREATE TRIGGER trg_transaction_fees_immutable BEFORE UPDATE OR DELETE ON transaction_fees FOR EACH ROW EXECUTE FUNCTION riaan_reject_ledger_mutation();",
    "CREATE TRIGGER trg_dividend_records_immutable BEFORE UPDATE OR DELETE ON dividend_records FOR EACH ROW EXECUTE FUNCTION riaan_reject_ledger_mutation();",
    "CREATE TRIGGER trg_accounts_broker_owner BEFORE INSERT OR UPDATE ON accounts FOR EACH ROW EXECUTE FUNCTION riaan_check_broker_conn_owner();",
    "CREATE TRIGGER trg_external_imports_broker_owner BEFORE INSERT OR UPDATE ON external_imports FOR EACH ROW EXECUTE FUNCTION riaan_check_broker_conn_owner();",
    "CREATE TRIGGER trg_corporate_actions_bump_version BEFORE UPDATE ON corporate_actions FOR EACH ROW EXECUTE FUNCTION riaan_bump_ca_event_version();",
    "CREATE CONSTRAINT TRIGGER trg_txn_entries_balanced_on_txn AFTER INSERT ON transactions DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION riaan_check_txn_balanced();",
    "CREATE CONSTRAINT TRIGGER trg_txn_entries_balanced_on_entry AFTER INSERT ON transaction_entries DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION riaan_check_txn_balanced();",
    "CREATE CONSTRAINT TRIGGER trg_txn_fees_reconcile_on_txn AFTER INSERT ON transactions DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION riaan_reconcile_txn_fees();",
    "CREATE CONSTRAINT TRIGGER trg_txn_fees_reconcile_on_entry AFTER INSERT ON transaction_entries DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION riaan_reconcile_txn_fees();",
    "CREATE CONSTRAINT TRIGGER trg_txn_fees_reconcile_on_fee AFTER INSERT ON transaction_fees DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION riaan_reconcile_txn_fees();",
]


def upgrade() -> None:
    # 1. portfolios
    op.create_table(
        "portfolios",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("base_currency", sa.String(3), nullable=False, server_default="INR"),
        sa.Column("cost_basis_method", sa.String(24), nullable=False, server_default="weighted_average"),
        sa.Column("tax_basis_method", sa.String(24), nullable=False, server_default="fifo"),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "name", name="uq_portfolios_user_portfolio_name"),
        sa.UniqueConstraint("id", "user_id", name="uq_portfolios_id_user_id"),
        sa.CheckConstraint("char_length(base_currency) = 3 AND base_currency = upper(base_currency)", name="ck_portfolios_base_currency_iso3"),
        sa.CheckConstraint("cost_basis_method IN ('fifo', 'weighted_average', 'specific_id')", name="ck_portfolios_valid_cost_basis_method"),
        sa.CheckConstraint("tax_basis_method IN ('fifo', 'weighted_average', 'specific_id')", name="ck_portfolios_valid_tax_basis_method"),
    )
    op.create_index("uq_portfolios_one_default_per_user", "portfolios", ["user_id"], unique=True, postgresql_where=sa.text("is_default = true"))
    op.create_index("ix_portfolios_user_active", "portfolios", ["user_id", "is_active"])

    # 2. accounts
    op.create_table(
        "accounts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("broker_connection_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("broker_connections.id", ondelete="SET NULL"), nullable=True),
        sa.Column("account_type", sa.String(32), nullable=False),
        sa.Column("institution_name", sa.String(100), nullable=False),
        sa.Column("label", sa.String(100), nullable=False),
        sa.Column("external_ref_encrypted", sa.Text(), nullable=True),
        sa.Column("external_ref_masked", sa.String(32), nullable=True),
        sa.Column("base_currency", sa.String(3), nullable=False, server_default="INR"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("metadata_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["portfolio_id", "user_id"], ["portfolios.id", "portfolios.user_id"], ondelete="RESTRICT", name="fk_accounts_portfolio_owner"),
        sa.UniqueConstraint("id", "user_id", "portfolio_id", name="uq_accounts_id_user_portfolio"),
        sa.UniqueConstraint("portfolio_id", "label", name="uq_accounts_portfolio_account_label"),
        sa.CheckConstraint(
            "account_type IN ('demat_equity', 'mf_folio', 'global_brokerage', 'crypto_exchange', 'crypto_wallet', 'cash_broker', 'cash_bank', 'retirement')",
            name="ck_accounts_valid_account_type",
        ),
        sa.CheckConstraint("char_length(base_currency) = 3 AND base_currency = upper(base_currency)", name="ck_accounts_base_currency_iso3"),
    )
    op.create_index("ix_accounts_user_portfolio", "accounts", ["user_id", "portfolio_id", "is_active"])

    # 3. asset_categories
    asset_categories_tbl = op.create_table(
        "asset_categories",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("asset_group", sa.String(24), nullable=False),
        sa.Column("default_allows_fractional", sa.Boolean(), nullable=False),
        sa.Column("default_quantity_scale", sa.SmallInteger(), nullable=False),
        sa.Column("default_valuation_basis", sa.String(24), nullable=False),
        sa.Column("default_stale_hours", sa.Integer(), nullable=False),
        sa.Column("default_tax_basis_method", sa.String(24), nullable=False, server_default="fifo"),
        sa.Column("default_perf_basis_method", sa.String(24), nullable=False, server_default="weighted_average"),
        sa.Column("settlement_days", sa.SmallInteger(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("code", name="uq_asset_categories_code"),
        sa.CheckConstraint("asset_group IN ('equity', 'mutual_fund', 'etf', 'crypto', 'cash')", name="ck_asset_categories_valid_asset_group"),
        sa.CheckConstraint("default_quantity_scale BETWEEN 0 AND 12", name="ck_asset_categories_valid_default_qty_scale"),
        sa.CheckConstraint("default_valuation_basis IN ('market_close', 'nav_eod', 'spot_24x7', 'par_value')", name="ck_asset_categories_valid_default_valuation_basis"),
        sa.CheckConstraint("default_stale_hours > 0", name="ck_asset_categories_positive_stale_hours"),
        sa.CheckConstraint("settlement_days >= 0", name="ck_asset_categories_non_negative_settlement_days"),
    )

    now = datetime.now(timezone.utc)
    op.bulk_insert(
        asset_categories_tbl,
        [
            {
                "id": uuid4(),
                "code": code,
                "name": name,
                "asset_group": group,
                "default_allows_fractional": frac,
                "default_quantity_scale": scale,
                "default_valuation_basis": val_basis,
                "default_stale_hours": stale_hrs,
                "default_tax_basis_method": tax_method,
                "default_perf_basis_method": perf_method,
                "settlement_days": settle_days,
                "created_at": now,
                "updated_at": now,
            }
            for code, name, group, frac, scale, val_basis, stale_hrs, tax_method, perf_method, settle_days in _SEED_ASSET_CATEGORIES
        ],
    )

    # 4. financial_instruments
    op.create_table(
        "financial_instruments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("category_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("asset_categories.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("canonical_symbol", sa.String(48), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("exchange_code", sa.String(20), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("country_code", sa.String(2), nullable=True),
        sa.Column("sector", sa.String(80), nullable=True),
        sa.Column("allows_fractional", sa.Boolean(), nullable=False),
        sa.Column("quantity_scale", sa.SmallInteger(), nullable=False),
        sa.Column("valuation_basis", sa.String(24), nullable=False),
        sa.Column("allows_short", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("metadata_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("exchange_code", "canonical_symbol", "currency", name="uq_financial_instruments_exchange_symbol_currency"),
        sa.CheckConstraint("quantity_scale BETWEEN 0 AND 12", name="ck_financial_instruments_valid_quantity_scale"),
        sa.CheckConstraint("char_length(currency) = 3 AND currency = upper(currency)", name="ck_financial_instruments_currency_iso3"),
        sa.CheckConstraint("valuation_basis IN ('market_close', 'nav_eod', 'spot_24x7', 'par_value')", name="ck_financial_instruments_valid_valuation_basis"),
        sa.CheckConstraint("allows_short = false", name="ck_financial_instruments_short_positions_deferred"),
    )
    op.create_index("ix_financial_instruments_category", "financial_instruments", ["category_id", "is_active"])
    op.create_index("ix_financial_instruments_exchange_symbol", "financial_instruments", ["exchange_code", "canonical_symbol"])

    # 5. instrument_identifiers
    op.create_table(
        "instrument_identifiers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("instrument_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("financial_instruments.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("id_type", sa.String(24), nullable=False),
        sa.Column("id_value", sa.String(80), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False, server_default="1900-01-01"),
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("id_type", "id_value", "effective_from", name="uq_instrument_identifiers_type_value_effective"),
        sa.CheckConstraint(
            "id_type IN ('isin', 'amfi_code', 'nse_symbol', 'bse_scrip', 'yahoo_ticker', 'cusip', 'figi', 'coingecko_id', 'rta_code', 'groww_symbol', 'other')",
            name="ck_instrument_identifiers_valid_id_type",
        ),
        sa.CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="ck_instrument_identifiers_valid_effective_range"),
    )
    op.create_index("ix_instrument_identifiers_lookup", "instrument_identifiers", ["id_type", "id_value"])
    op.create_index("ix_instrument_identifiers_instrument", "instrument_identifiers", ["instrument_id", "id_type"])

    # 6. corporate_actions (global event catalog)
    op.create_table(
        "corporate_actions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("instrument_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("financial_instruments.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("target_instrument_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("financial_instruments.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("action_type", sa.String(24), nullable=False),
        sa.Column("announcement_date", sa.Date(), nullable=True),
        sa.Column("ex_date", sa.Date(), nullable=False),
        sa.Column("record_date", sa.Date(), nullable=True),
        sa.Column("allotment_date", sa.Date(), nullable=True),
        sa.Column("pay_date", sa.Date(), nullable=True),
        sa.Column("ratio_numerator", sa.Numeric(20, 10), nullable=True),
        sa.Column("ratio_denominator", sa.Numeric(20, 10), nullable=True),
        sa.Column("cost_allocation_ratio", sa.Numeric(20, 10), nullable=True),
        sa.Column("cash_per_unit", sa.Numeric(24, 10), nullable=True),
        sa.Column("currency", sa.String(3), nullable=True),
        sa.Column("issue_price_per_unit", sa.Numeric(24, 10), nullable=True),
        sa.Column("cash_in_lieu_policy", sa.String(24), nullable=False, server_default="book_cash"),
        sa.Column("source_type", sa.String(24), nullable=False),
        sa.Column("provider_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("data_providers.id", ondelete="SET NULL"), nullable=True),
        sa.Column("external_event_key", sa.String(120), nullable=False),
        sa.Column("event_status", sa.String(20), nullable=False, server_default="announced"),
        sa.Column("event_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("metadata_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("instrument_id", "action_type", "ex_date", "external_event_key", name="uq_corporate_actions_event_key"),
        sa.CheckConstraint(
            "action_type IN ('SPLIT', 'REVERSE_SPLIT', 'BONUS', 'DIVIDEND', 'DIVIDEND_REINVEST', 'MERGER', 'DEMERGER', 'RIGHTS_ISSUE', 'SYMBOL_CHANGE', 'ISIN_CHANGE')",
            name="ck_corporate_actions_valid_action_type",
        ),
        sa.CheckConstraint("event_status IN ('announced', 'verified', 'cancelled', 'superseded')", name="ck_corporate_actions_valid_event_status"),
        sa.CheckConstraint("source_type IN ('provider_feed', 'exchange_filing', 'manual', 'cas_inferred')", name="ck_corporate_actions_valid_source_type"),
        sa.CheckConstraint("event_version >= 1", name="ck_corporate_actions_positive_event_version"),
        sa.CheckConstraint("ratio_numerator IS NULL OR ratio_numerator > 0", name="ck_corporate_actions_positive_ratio_num"),
        sa.CheckConstraint("ratio_denominator IS NULL OR ratio_denominator > 0", name="ck_corporate_actions_positive_ratio_den"),
        sa.CheckConstraint("cost_allocation_ratio IS NULL OR (cost_allocation_ratio >= 0 AND cost_allocation_ratio <= 1)", name="ck_corporate_actions_valid_cost_alloc_ratio"),
        sa.CheckConstraint("currency IS NULL OR (char_length(currency) = 3 AND currency = upper(currency))", name="ck_corporate_actions_currency_iso3"),
    )
    op.create_index("ix_corp_actions_instrument_ex", "corporate_actions", ["instrument_id", "ex_date"])
    op.create_index("ix_corp_actions_event_status", "corporate_actions", ["event_status", "ex_date"])

    # 7. external_imports
    op.create_table(
        "external_imports",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("account_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("broker_connection_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("broker_connections.id", ondelete="SET NULL"), nullable=True),
        sa.Column("provider_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("data_providers.id", ondelete="SET NULL"), nullable=True),
        sa.Column("source_type", sa.String(24), nullable=False),
        sa.Column("original_filename", sa.String(255), nullable=True),
        sa.Column("file_sha256", sa.String(64), nullable=False),
        sa.Column("file_size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("mime_type", sa.String(100), nullable=True),
        sa.Column("vault_path_encrypted", sa.Text(), nullable=True),
        sa.Column("statement_from", sa.Date(), nullable=True),
        sa.Column("statement_to", sa.Date(), nullable=True),
        sa.Column("parser_version", sa.String(32), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("total_rows", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("valid_rows", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("duplicate_rows", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_rows", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("committed_rows", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_summary", sa.Text(), nullable=True),
        sa.Column("summary_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("committed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "file_sha256", name="uq_external_imports_user_file_sha256"),
        sa.UniqueConstraint("id", "user_id", "portfolio_id", name="uq_external_imports_id_user_portfolio"),
        sa.ForeignKeyConstraint(["portfolio_id", "user_id"], ["portfolios.id", "portfolios.user_id"], ondelete="RESTRICT", name="fk_external_imports_portfolio_owner"),
        sa.ForeignKeyConstraint(["account_id", "user_id", "portfolio_id"], ["accounts.id", "accounts.user_id", "accounts.portfolio_id"], ondelete="RESTRICT", name="fk_external_imports_account_owner"),
        sa.CheckConstraint(
            "source_type IN ('groww_csv', 'groww_xlsx', 'groww_pdf', 'cas_cams', 'cas_kfintech', 'cas_nsdl_cdsl', 'generic_csv', 'generic_xlsx', 'broker_sync', 'manual_nav')",
            name="ck_external_imports_valid_source_type",
        ),
        sa.CheckConstraint(
            "status IN ('UPLOADED', 'PARSED', 'VALIDATED', 'PREVIEWED', 'COMMITTED', 'PARTIALLY_FAILED', 'FAILED', 'CANCELLED')",
            name="ck_external_imports_valid_import_status",
        ),
        sa.CheckConstraint("file_size_bytes >= 0", name="ck_external_imports_non_negative_size"),
        sa.CheckConstraint("char_length(file_sha256) = 64", name="ck_external_imports_file_sha256_len"),
        sa.CheckConstraint("statement_to IS NULL OR statement_from IS NULL OR statement_to >= statement_from", name="ck_external_imports_valid_statement_period"),
    )
    op.create_index("ix_external_imports_user_status", "external_imports", ["user_id", "status", sa.text("created_at DESC")])

    # 8. transactions (back-edge FKs to import_records & corporate_action_applications added right after)
    op.create_table(
        "transactions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("txn_type", sa.String(24), nullable=False),
        sa.Column("txn_subtype", sa.String(32), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="posted"),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("settlement_date", sa.Date(), nullable=True),
        sa.Column("settlement_status", sa.String(20), nullable=False, server_default="UNCONFIRMED"),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sequence_no", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("fx_rate_to_base", sa.Numeric(20, 10), nullable=False, server_default="1"),
        sa.Column("base_currency", sa.String(3), nullable=False),
        sa.Column("gross_amount", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("total_fees", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("total_taxes", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("total_fees_base", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("total_taxes_base", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("net_amount", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("is_external_cash_flow", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("source_type", sa.String(24), nullable=False),
        sa.Column("import_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("import_record_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("corporate_action_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("corporate_actions.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("corporate_action_application_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("external_ref_id", sa.String(120), nullable=True),
        sa.Column("correlation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("reverses_txn_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("is_reversal", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("dedup_hash", sa.String(64), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("metadata_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_txid", _XID8(), nullable=False, server_default=sa.text("pg_current_xact_id()")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("portfolio_id", "dedup_hash", name="uq_transactions_portfolio_dedup_hash"),
        sa.UniqueConstraint("reverses_txn_id", name="uq_transactions_unique_reversal_target"),
        sa.UniqueConstraint("portfolio_id", "trade_date", "sequence_no", name="uq_transactions_portfolio_date_seq"),
        sa.UniqueConstraint("id", "user_id", "portfolio_id", "account_id", name="uq_transactions_id_user_port_acct"),
        sa.UniqueConstraint("id", "user_id", "portfolio_id", name="uq_transactions_id_user_port"),
        sa.ForeignKeyConstraint(["account_id", "user_id", "portfolio_id"], ["accounts.id", "accounts.user_id", "accounts.portfolio_id"], ondelete="RESTRICT", name="fk_transactions_account_owner"),
        sa.ForeignKeyConstraint(["import_id", "user_id", "portfolio_id"], ["external_imports.id", "external_imports.user_id", "external_imports.portfolio_id"], ondelete="RESTRICT", name="fk_transactions_import_owner"),
        sa.ForeignKeyConstraint(["reverses_txn_id", "user_id", "portfolio_id", "account_id"], ["transactions.id", "transactions.user_id", "transactions.portfolio_id", "transactions.account_id"], ondelete="RESTRICT", name="fk_transactions_reversal_owner"),
        sa.CheckConstraint("fx_rate_to_base > 0", name="ck_transactions_positive_fx_rate"),
        sa.CheckConstraint("status IN ('posted')", name="ck_transactions_posted_status_only"),
        sa.CheckConstraint(
            "txn_type IN ('BUY','SELL','DEPOSIT','WITHDRAWAL','DIVIDEND','INTEREST','FEES','TAX','SPLIT','BONUS','MERGER','REINVESTMENT','TRANSFER_IN','TRANSFER_OUT','ADJUSTMENT','REVERSAL')",
            name="ck_transactions_valid_txn_type",
        ),
        sa.CheckConstraint(
            "source_type IN ('manual','groww_csv','groww_xlsx','cas_cams','cas_kfintech','cas_nsdl_cdsl','generic_csv','broker_sync','corporate_action','system_reversal','adjustment')",
            name="ck_transactions_valid_source_type",
        ),
        sa.CheckConstraint(
            "char_length(currency) = 3 AND currency = upper(currency) AND char_length(base_currency) = 3 AND base_currency = upper(base_currency)",
            name="ck_transactions_currencies_iso3",
        ),
        sa.CheckConstraint(
            "(txn_type = 'REVERSAL' AND is_reversal = true AND reverses_txn_id IS NOT NULL AND notes IS NOT NULL AND length(btrim(notes)) > 0) "
            "OR (txn_type <> 'REVERSAL' AND is_reversal = false AND reverses_txn_id IS NULL)",
            name="ck_transactions_bidirectional_reversal_invariant",
        ),
        sa.CheckConstraint("settlement_status IN ('CONFIRMED', 'INFERRED_CALENDAR', 'UNCONFIRMED')", name="ck_transactions_valid_settlement_status"),
        sa.CheckConstraint(
            "(settlement_status = 'UNCONFIRMED' AND settlement_date IS NULL) "
            "OR (settlement_status IN ('CONFIRMED', 'INFERRED_CALENDAR') AND settlement_date IS NOT NULL AND settlement_date >= trade_date)",
            name="ck_transactions_bidirectional_settlement_invariant",
        ),
        sa.CheckConstraint("txn_type != 'ADJUSTMENT' OR (notes IS NOT NULL AND length(btrim(notes)) > 0)", name="ck_transactions_adjustment_requires_notes"),
        sa.CheckConstraint("import_record_id IS NULL OR import_id IS NOT NULL", name="ck_transactions_import_record_requires_import"),
        sa.CheckConstraint("corporate_action_application_id IS NULL OR corporate_action_id IS NOT NULL", name="ck_transactions_ca_app_requires_ca"),
        sa.CheckConstraint("gross_amount >= 0 AND total_fees >= 0 AND total_taxes >= 0 AND total_fees_base >= 0 AND total_taxes_base >= 0", name="ck_transactions_non_negative_header_amounts"),
        sa.CheckConstraint("char_length(dedup_hash) = 64", name="ck_transactions_dedup_hash_sha256"),
    )
    op.create_index("ix_transactions_portfolio_date", "transactions", ["portfolio_id", "trade_date", "sequence_no"])
    op.create_index("ix_transactions_account_date", "transactions", ["account_id", "trade_date"])
    op.create_index("ix_transactions_account_settle", "transactions", ["account_id", "settlement_status", "settlement_date"])
    op.create_index("ix_transactions_user_type", "transactions", ["user_id", "txn_type", "trade_date"])
    op.create_index("ix_transactions_correlation", "transactions", ["correlation_id"], postgresql_where=sa.text("correlation_id IS NOT NULL"))
    op.create_index("ix_transactions_import", "transactions", ["import_id"], postgresql_where=sa.text("import_id IS NOT NULL"))
    op.create_index("ix_transactions_ca_app", "transactions", ["corporate_action_application_id"], postgresql_where=sa.text("corporate_action_application_id IS NOT NULL"))

    # 9. import_records
    op.create_table(
        "import_records",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("import_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("row_number", sa.Integer(), nullable=False),
        sa.Column("record_kind", sa.String(20), nullable=False),
        sa.Column("raw_payload_encrypted", sa.Text(), nullable=False),
        sa.Column("normalized_json", postgresql.JSONB(), nullable=True),
        sa.Column("candidate_dedup_hash", sa.String(64), nullable=True),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("posted_txn_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("validation_errors_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("import_id", "row_number", name="uq_import_records_import_row_number"),
        sa.UniqueConstraint("id", "import_id", "user_id", "portfolio_id", name="uq_import_records_id_imp_user_port"),
        sa.ForeignKeyConstraint(["import_id", "user_id", "portfolio_id"], ["external_imports.id", "external_imports.user_id", "external_imports.portfolio_id"], ondelete="RESTRICT", name="fk_import_records_import_owner"),
        sa.ForeignKeyConstraint(["posted_txn_id", "user_id", "portfolio_id"], ["transactions.id", "transactions.user_id", "transactions.portfolio_id"], ondelete="RESTRICT", name="fk_import_records_posted_txn_owner"),
        sa.CheckConstraint("row_number >= 1", name="ck_import_records_positive_row_number"),
        sa.CheckConstraint("record_kind IN ('transaction', 'holding_snapshot', 'cash_balance', 'corporate_action', 'dividend', 'unknown')", name="ck_import_records_valid_record_kind"),
        sa.CheckConstraint("status IN ('STAGED', 'VALID', 'INVALID', 'DUPLICATE_EXACT', 'DUPLICATE_SUSPECTED', 'COMMITTED', 'SKIPPED_BY_USER')", name="ck_import_records_valid_record_status"),
    )
    op.create_index("ix_import_records_status", "import_records", ["import_id", "status"])
    op.create_index("ix_import_records_dedup", "import_records", ["candidate_dedup_hash"], postgresql_where=sa.text("candidate_dedup_hash IS NOT NULL"))

    # 10. corporate_action_applications
    op.create_table(
        "corporate_action_applications",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("corporate_action_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("corporate_actions.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("application_seq", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("idempotency_key", sa.String(64), nullable=False),
        sa.Column("application_status", sa.String(24), nullable=False, server_default="PENDING"),
        sa.Column("eligible_quantity", sa.Numeric(28, 12), nullable=True),
        sa.Column("calculated_new_qty", sa.Numeric(28, 12), nullable=True),
        sa.Column("fractional_qty_residual", sa.Numeric(28, 12), nullable=True),
        sa.Column("cash_in_lieu_expected", sa.Numeric(24, 6), nullable=True),
        sa.Column("duplicate_check_status", sa.String(24), nullable=False, server_default="NOT_CHECKED"),
        sa.Column("matched_external_txn_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("preview_snapshot_json", postgresql.JSONB(), nullable=True),
        sa.Column("preview_sha256", sa.String(64), nullable=True),
        sa.Column("corporate_action_event_version", sa.Integer(), nullable=True),
        sa.Column("corporate_action_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_by_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error_summary", sa.Text(), nullable=True),
        sa.Column("reversal_correlation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("reversal_txn_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("reversed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("idempotency_key", name="uq_corporate_action_applications_idempotency_key"),
        sa.UniqueConstraint("corporate_action_id", "account_id", "application_seq", name="uq_corporate_action_applications_ca_acct_seq"),
        sa.UniqueConstraint("id", "corporate_action_id", "user_id", "portfolio_id", "account_id", name="uq_corporate_action_applications_id_ca_user_port_acct"),
        sa.ForeignKeyConstraint(["account_id", "user_id", "portfolio_id"], ["accounts.id", "accounts.user_id", "accounts.portfolio_id"], ondelete="RESTRICT", name="fk_ca_app_account_owner"),
        sa.ForeignKeyConstraint(["matched_external_txn_id", "user_id", "portfolio_id", "account_id"], ["transactions.id", "transactions.user_id", "transactions.portfolio_id", "transactions.account_id"], ondelete="RESTRICT", name="fk_ca_app_matched_txn_owner"),
        sa.ForeignKeyConstraint(["reversal_txn_id", "user_id", "portfolio_id", "account_id"], ["transactions.id", "transactions.user_id", "transactions.portfolio_id", "transactions.account_id"], ondelete="RESTRICT", name="fk_ca_app_reversal_txn_owner"),
        sa.CheckConstraint("application_seq >= 1 AND attempt_count >= 0", name="ck_corporate_action_applications_valid_seq_attempts"),
        sa.CheckConstraint("application_status IN ('PENDING', 'PREVIEWED', 'APPROVED', 'APPLIED', 'SKIPPED_DUPLICATE', 'SKIPPED_INELIGIBLE', 'FAILED', 'REVERSED')", name="ck_corporate_action_applications_valid_app_status"),
        sa.CheckConstraint("duplicate_check_status IN ('NOT_CHECKED', 'NO_MATCH', 'MATCHED_EXTERNAL_TXN', 'AMBIGUOUS_REVIEW')", name="ck_corporate_action_applications_valid_dup_check_status"),
        sa.CheckConstraint("application_status <> 'APPLIED' OR applied_at IS NOT NULL", name="ck_corporate_action_applications_applied_requires_timestamp"),
        sa.CheckConstraint("application_status <> 'REVERSED' OR reversed_at IS NOT NULL", name="ck_corporate_action_applications_reversed_requires_timestamp"),
        sa.CheckConstraint("duplicate_check_status <> 'MATCHED_EXTERNAL_TXN' OR matched_external_txn_id IS NOT NULL", name="ck_corporate_action_applications_matched_dup_requires_txn"),
        sa.CheckConstraint("char_length(idempotency_key) = 64", name="ck_corporate_action_applications_idempotency_key_sha256"),
    )
    op.create_index("uq_ca_app_one_active", "corporate_action_applications", ["corporate_action_id", "account_id"], unique=True, postgresql_where=sa.text("application_status NOT IN ('REVERSED', 'FAILED')"))
    op.create_index("ix_ca_app_user_status", "corporate_action_applications", ["user_id", "portfolio_id", "application_status"])

    # Close circular back-edge FKs on transactions now that import_records & corporate_action_applications exist.
    op.create_foreign_key(
        "fk_transactions_import_record_owner",
        "transactions",
        "import_records",
        ["import_record_id", "import_id", "user_id", "portfolio_id"],
        ["id", "import_id", "user_id", "portfolio_id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_transactions_ca_app_owner",
        "transactions",
        "corporate_action_applications",
        ["corporate_action_application_id", "corporate_action_id", "user_id", "portfolio_id", "account_id"],
        ["id", "corporate_action_id", "user_id", "portfolio_id", "account_id"],
        ondelete="RESTRICT",
    )

    # 11. transaction_entries
    op.create_table(
        "transaction_entries",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("transaction_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("line_no", sa.SmallInteger(), nullable=False),
        sa.Column("entry_account_type", sa.String(24), nullable=False),
        sa.Column("instrument_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("financial_instruments.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("direction", sa.String(6), nullable=False),
        sa.Column("quantity", sa.Numeric(28, 12), nullable=False, server_default="0"),
        sa.Column("unit_price", sa.Numeric(24, 10), nullable=True),
        sa.Column("amount", sa.Numeric(24, 6), nullable=False),
        sa.Column("capitalized_fee_amount", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("capitalized_fee_base_amount", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("fx_rate_to_base", sa.Numeric(20, 10), nullable=False, server_default="1"),
        sa.Column("base_amount", sa.Numeric(24, 6), nullable=False),
        sa.Column("base_currency", sa.String(3), nullable=False),
        sa.Column("memo", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("transaction_id", "line_no", name="uq_transaction_entries_txn_line_no"),
        sa.UniqueConstraint("id", "transaction_id", name="uq_transaction_entries_id_txn_id"),
        sa.CheckConstraint(
            "entry_account_type IN ('CASH', 'ASSET_POSITION', 'COST_BASIS_CLEARING', 'EXTERNAL_CAPITAL', 'INCOME_DIVIDEND', 'INCOME_INTEREST', 'EXPENSE_FEE', 'EXPENSE_TAX', 'REALIZED_GAIN_LOSS', 'FX_GAIN_LOSS', 'CORPORATE_ACTION_CLEARING', 'ADJUSTMENT_SUSPENSE')",
            name="ck_transaction_entries_valid_entry_account_type",
        ),
        sa.CheckConstraint("direction IN ('DEBIT', 'CREDIT')", name="ck_transaction_entries_valid_direction"),
        sa.CheckConstraint("amount >= 0 AND base_amount >= 0 AND quantity >= 0", name="ck_transaction_entries_non_negative_amounts_and_qty"),
        sa.CheckConstraint("capitalized_fee_amount >= 0 AND capitalized_fee_base_amount >= 0 AND capitalized_fee_amount <= amount AND capitalized_fee_base_amount <= base_amount", name="ck_transaction_entries_valid_capitalized_fee_bounds"),
        sa.CheckConstraint("entry_account_type = 'ASSET_POSITION' OR (capitalized_fee_amount = 0 AND capitalized_fee_base_amount = 0)", name="ck_transaction_entries_capitalized_fee_asset_only"),
        sa.CheckConstraint("fx_rate_to_base > 0", name="ck_transaction_entries_positive_fx_rate"),
        sa.CheckConstraint("line_no >= 1", name="ck_transaction_entries_positive_line_no"),
        sa.CheckConstraint("entry_account_type != 'ASSET_POSITION' OR instrument_id IS NOT NULL", name="ck_transaction_entries_asset_entry_requires_instrument"),
        sa.CheckConstraint("char_length(currency) = 3 AND currency = upper(currency) AND char_length(base_currency) = 3 AND base_currency = upper(base_currency)", name="ck_transaction_entries_currencies_iso3"),
    )
    op.create_index("ix_txn_entries_txn", "transaction_entries", ["transaction_id"])
    op.create_index("ix_txn_entries_instrument", "transaction_entries", ["instrument_id", "created_at"], postgresql_where=sa.text("instrument_id IS NOT NULL"))
    op.create_index("ix_txn_entries_account_type", "transaction_entries", ["entry_account_type"])

    # 12. transaction_fees
    op.create_table(
        "transaction_fees",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("transaction_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("journal_entry_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reverses_fee_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("transaction_fees.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("fee_type", sa.String(32), nullable=False),
        sa.Column("is_tax", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("capitalized_in_cost", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("amount", sa.Numeric(24, 6), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("fx_rate_to_base", sa.Numeric(20, 10), nullable=False, server_default="1"),
        sa.Column("base_amount", sa.Numeric(24, 6), nullable=False),
        sa.Column("base_currency", sa.String(3), nullable=False),
        sa.Column("fee_instrument_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("financial_instruments.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("fee_instrument_qty", sa.Numeric(28, 12), nullable=True),
        sa.Column("notes", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("id", "transaction_id", name="uq_transaction_fees_id_txn_id"),
        sa.UniqueConstraint("reverses_fee_id", name="uq_transaction_fees_unique_fee_reversal_target"),
        sa.ForeignKeyConstraint(["journal_entry_id", "transaction_id"], ["transaction_entries.id", "transaction_entries.transaction_id"], ondelete="RESTRICT", name="fk_txn_fees_journal_entry_same_txn"),
        sa.CheckConstraint(
            "fee_type IN ('BROKERAGE', 'STT', 'EXCHANGE_TXN_FEE', 'SEBI_FEE', 'STAMP_DUTY', 'GST', 'DP_CHARGE', 'EXIT_LOAD', 'NETWORK_GAS_FEE', 'TDS', 'FOREIGN_WITHHOLDING_TAX', 'SECURITIES_TAX', 'CLEARING_FEE', 'FX_SPREAD', 'OTHER_FEE', 'OTHER_TAX')",
            name="ck_transaction_fees_valid_fee_type",
        ),
        sa.CheckConstraint("amount >= 0 AND base_amount >= 0 AND fx_rate_to_base > 0", name="ck_transaction_fees_non_negative_fee_amounts"),
        sa.CheckConstraint("(fee_instrument_id IS NULL AND fee_instrument_qty IS NULL) OR (fee_instrument_id IS NOT NULL AND fee_instrument_qty > 0)", name="ck_transaction_fees_fee_instrument_qty_pair"),
        sa.CheckConstraint("char_length(currency) = 3 AND currency = upper(currency) AND char_length(base_currency) = 3 AND base_currency = upper(base_currency)", name="ck_transaction_fees_currencies_iso3"),
    )
    op.create_index("ix_txn_fees_txn", "transaction_fees", ["transaction_id"])
    op.create_index("ix_txn_fees_entry", "transaction_fees", ["journal_entry_id"])
    op.create_index("ix_txn_fees_type", "transaction_fees", ["fee_type", "is_tax"])

    # 13. dividend_records
    op.create_table(
        "dividend_records",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("instrument_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("financial_instruments.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("corporate_action_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("corporate_actions.id", ondelete="SET NULL"), nullable=True),
        sa.Column("transaction_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("dividend_type", sa.String(24), nullable=False),
        sa.Column("ex_date", sa.Date(), nullable=True),
        sa.Column("record_date", sa.Date(), nullable=True),
        sa.Column("pay_date", sa.Date(), nullable=False),
        sa.Column("eligible_quantity", sa.Numeric(28, 12), nullable=True),
        sa.Column("rate_per_unit", sa.Numeric(24, 10), nullable=True),
        sa.Column("gross_amount", sa.Numeric(24, 6), nullable=False),
        sa.Column("tax_withheld", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("net_amount", sa.Numeric(24, 6), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("fx_rate_to_base", sa.Numeric(20, 10), nullable=False, server_default="1"),
        sa.Column("net_amount_base", sa.Numeric(24, 6), nullable=False),
        sa.Column("base_currency", sa.String(3), nullable=False),
        sa.Column("reinvested_units", sa.Numeric(28, 12), nullable=True),
        sa.Column("reinvested_nav", sa.Numeric(24, 10), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("transaction_id", name="uq_dividend_records_unique_txn"),
        sa.ForeignKeyConstraint(["account_id", "user_id", "portfolio_id"], ["accounts.id", "accounts.user_id", "accounts.portfolio_id"], ondelete="RESTRICT", name="fk_dividend_records_account_owner"),
        sa.ForeignKeyConstraint(["transaction_id", "user_id", "portfolio_id", "account_id"], ["transactions.id", "transactions.user_id", "transactions.portfolio_id", "transactions.account_id"], ondelete="RESTRICT", name="fk_dividend_records_txn_owner"),
        sa.CheckConstraint("dividend_type IN ('CASH_DIVIDEND', 'INTERIM', 'FINAL', 'SPECIAL', 'IDCW_PAYOUT', 'IDCW_REINVEST', 'DRIP', 'INTEREST_DIST')", name="ck_dividend_records_valid_dividend_type"),
        sa.CheckConstraint("gross_amount >= 0 AND tax_withheld >= 0 AND net_amount >= 0 AND net_amount = gross_amount - tax_withheld", name="ck_dividend_records_valid_dividend_amounts"),
        sa.CheckConstraint("fx_rate_to_base > 0", name="ck_dividend_records_positive_fx_rate"),
        sa.CheckConstraint("char_length(currency) = 3 AND currency = upper(currency) AND char_length(base_currency) = 3 AND base_currency = upper(base_currency)", name="ck_dividend_records_currencies_iso3"),
    )
    op.create_index("ix_dividend_records_portfolio_pay", "dividend_records", ["portfolio_id", "pay_date"])
    op.create_index("ix_dividend_records_instrument", "dividend_records", ["instrument_id", "pay_date"])

    # 14. cash_balances
    op.create_table(
        "cash_balances",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("trade_date_balance", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("settled_balance", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("unsettled_receivable", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("unsettled_payable", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("unsettled_balance", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("unconfirmed_receivable", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("unconfirmed_payable", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("unconfirmed_balance", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("available_balance", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("negative_cash_status", sa.String(32), nullable=False, server_default="OK"),
        sa.Column("as_of_date", sa.Date(), nullable=False),
        sa.Column("last_txn_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("recomputed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("account_id", "currency", name="uq_cash_balances_account_currency"),
        sa.ForeignKeyConstraint(["account_id", "user_id", "portfolio_id"], ["accounts.id", "accounts.user_id", "accounts.portfolio_id"], ondelete="RESTRICT", name="fk_cash_balances_account_owner"),
        sa.ForeignKeyConstraint(["last_txn_id", "user_id", "portfolio_id", "account_id"], ["transactions.id", "transactions.user_id", "transactions.portfolio_id", "transactions.account_id"], ondelete="RESTRICT", name="fk_cash_balances_last_txn_owner"),
        sa.CheckConstraint("char_length(currency) = 3 AND currency = upper(currency)", name="ck_cash_balances_currency_iso3"),
        sa.CheckConstraint("unsettled_receivable >= 0 AND unsettled_payable >= 0 AND unconfirmed_receivable >= 0 AND unconfirmed_payable >= 0", name="ck_cash_balances_non_negative_pending_buckets"),
        sa.CheckConstraint("unsettled_balance = unsettled_receivable - unsettled_payable", name="ck_cash_balances_unsettled_balance_identity"),
        sa.CheckConstraint("unconfirmed_balance = unconfirmed_receivable - unconfirmed_payable", name="ck_cash_balances_unconfirmed_balance_identity"),
        sa.CheckConstraint("trade_date_balance = settled_balance + unsettled_balance + unconfirmed_balance", name="ck_cash_balances_trade_date_balance_identity"),
        sa.CheckConstraint("available_balance = settled_balance - unsettled_payable - unconfirmed_payable", name="ck_cash_balances_available_balance_identity"),
        sa.CheckConstraint("negative_cash_status IN ('OK', 'NEGATIVE_SETTLED_UNSETTLED_TIMING', 'NEGATIVE_CASH_OUT_OF_ORDER')", name="ck_cash_balances_valid_negative_cash_status"),
    )
    op.create_index("ix_cash_balances_portfolio", "cash_balances", ["portfolio_id", "currency"])

    # 15. price_history
    op.create_table(
        "price_history",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column("instrument_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("financial_instruments.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("provider_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("data_providers.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("price_date", sa.Date(), nullable=False),
        sa.Column("price_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("interval", sa.String(8), nullable=False, server_default="1D"),
        sa.Column("price_type", sa.String(16), nullable=False),
        sa.Column("is_adjusted", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("open_price", sa.Numeric(24, 10), nullable=True),
        sa.Column("high_price", sa.Numeric(24, 10), nullable=True),
        sa.Column("low_price", sa.Numeric(24, 10), nullable=True),
        sa.Column("close_price", sa.Numeric(24, 10), nullable=False),
        sa.Column("volume", sa.Numeric(28, 6), nullable=True),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("is_latest", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("parquet_ref", sa.String(255), nullable=True),
        sa.Column("checksum_sha256", sa.String(64), nullable=True),
        sa.UniqueConstraint("instrument_id", "provider_id", "price_timestamp", "interval", "is_adjusted", name="uq_price_history_inst_prov_ts_int_adj"),
        sa.CheckConstraint("close_price >= 0", name="ck_price_history_non_negative_close_price"),
        sa.CheckConstraint("open_price IS NULL OR open_price >= 0", name="ck_price_history_non_negative_open_price"),
        sa.CheckConstraint("interval IN ('1D', '1H', 'SPOT', 'NAV')", name="ck_price_history_valid_interval"),
        sa.CheckConstraint("price_type IN ('EOD_CLOSE', 'NAV', 'SPOT', 'DELAYED', 'MANUAL')", name="ck_price_history_valid_price_type"),
        sa.CheckConstraint("char_length(currency) = 3 AND currency = upper(currency)", name="ck_price_history_currency_iso3"),
    )
    op.create_index("ix_price_history_latest", "price_history", ["instrument_id", "is_adjusted", "is_latest"], postgresql_where=sa.text("is_latest = true"))
    op.create_index("ix_price_history_inst_date", "price_history", ["instrument_id", sa.text("price_date DESC"), "price_type"])

    # 16. currency_exchange_rates
    op.create_table(
        "currency_exchange_rates",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column("base_currency", sa.String(10), nullable=False),
        sa.Column("quote_currency", sa.String(10), nullable=False),
        sa.Column("rate", sa.Numeric(20, 10), nullable=False),
        sa.Column("rate_date", sa.Date(), nullable=False),
        sa.Column("rate_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rate_type", sa.String(16), nullable=False),
        sa.Column("provider_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("data_providers.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("is_latest", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("base_currency", "quote_currency", "rate_date", "provider_id", "rate_type", name="uq_currency_exchange_rates_fx_pair_date_prov_type"),
        sa.CheckConstraint("rate > 0", name="ck_currency_exchange_rates_positive_rate"),
        sa.CheckConstraint("base_currency <> quote_currency", name="ck_currency_exchange_rates_distinct_currency_pair"),
        sa.CheckConstraint("base_currency = upper(base_currency) AND quote_currency = upper(quote_currency)", name="ck_currency_exchange_rates_uppercase_pair"),
        sa.CheckConstraint("rate_type IN ('REFERENCE_EOD', 'SPOT', 'MANUAL', 'INVERSE_DERIVED')", name="ck_currency_exchange_rates_valid_rate_type"),
    )
    op.create_index("ix_fx_rates_pair_date", "currency_exchange_rates", ["base_currency", "quote_currency", sa.text("rate_date DESC")])
    op.create_index("ix_fx_rates_latest", "currency_exchange_rates", ["base_currency", "quote_currency"], postgresql_where=sa.text("is_latest = true"))

    # 17. position_snapshots
    op.create_table(
        "position_snapshots",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("instrument_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("financial_instruments.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("as_of_date", sa.Date(), nullable=False),
        sa.Column("is_latest", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("quantity", sa.Numeric(28, 12), nullable=False),
        sa.Column("avg_cost_native", sa.Numeric(24, 10), nullable=False, server_default="0"),
        sa.Column("avg_cost_base", sa.Numeric(24, 10), nullable=False, server_default="0"),
        sa.Column("cost_basis_native", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("cost_basis_base", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("native_currency", sa.String(3), nullable=False),
        sa.Column("base_currency", sa.String(3), nullable=False),
        sa.Column("market_price_native", sa.Numeric(24, 10), nullable=True),
        sa.Column("price_history_id", sa.BigInteger(), sa.ForeignKey("price_history.id", ondelete="SET NULL"), nullable=True),
        sa.Column("price_timestamp", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fx_rate_used", sa.Numeric(20, 10), nullable=True),
        sa.Column("fx_rate_id", sa.BigInteger(), sa.ForeignKey("currency_exchange_rates.id", ondelete="SET NULL"), nullable=True),
        sa.Column("market_value_native", sa.Numeric(24, 6), nullable=True),
        sa.Column("market_value_base", sa.Numeric(24, 6), nullable=True),
        sa.Column("unrealized_pnl_native", sa.Numeric(24, 6), nullable=True),
        sa.Column("unrealized_pnl_base", sa.Numeric(24, 6), nullable=True),
        sa.Column("unrealized_fx_pnl_base", sa.Numeric(24, 6), nullable=True),
        sa.Column("realized_pnl_cum_base", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("dividends_cum_base", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("freshness_status", sa.String(16), nullable=False),
        sa.Column("valuation_status", sa.String(16), nullable=False),
        sa.Column("recomputed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("portfolio_id", "account_id", "instrument_id", "as_of_date", name="uq_position_snapshots_pos_snap_unique"),
        sa.ForeignKeyConstraint(["account_id", "user_id", "portfolio_id"], ["accounts.id", "accounts.user_id", "accounts.portfolio_id"], ondelete="RESTRICT", name="fk_position_snapshots_account_owner"),
        sa.CheckConstraint("quantity >= 0", name="ck_position_snapshots_non_negative_quantity"),
        sa.CheckConstraint("freshness_status IN ('FRESH', 'DELAYED', 'STALE', 'MISSING')", name="ck_position_snapshots_valid_freshness_status"),
        sa.CheckConstraint("valuation_status IN ('COMPLETE', 'ESTIMATED', 'INCOMPLETE')", name="ck_position_snapshots_valid_valuation_status"),
        sa.CheckConstraint("char_length(native_currency) = 3 AND native_currency = upper(native_currency) AND char_length(base_currency) = 3 AND base_currency = upper(base_currency)", name="ck_position_snapshots_currencies_iso3"),
    )
    op.create_index("ix_pos_snap_latest", "position_snapshots", ["portfolio_id", "is_latest"], postgresql_where=sa.text("is_latest = true"))
    op.create_index("ix_pos_snap_user_date", "position_snapshots", ["user_id", "as_of_date"])

    # 18. portfolio_valuations
    op.create_table(
        "portfolio_valuations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("valuation_date", sa.Date(), nullable=False),
        sa.Column("base_currency", sa.String(3), nullable=False),
        sa.Column("total_market_value", sa.Numeric(24, 6), nullable=True),
        sa.Column("valued_market_value", sa.Numeric(24, 6), nullable=False),
        sa.Column("cash_value", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("total_invested_net", sa.Numeric(24, 6), nullable=False),
        sa.Column("total_cost_basis", sa.Numeric(24, 6), nullable=False),
        sa.Column("unrealized_pnl", sa.Numeric(24, 6), nullable=True),
        sa.Column("realized_pnl_cum", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("dividends_cum", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("fees_cum", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("taxes_cum", sa.Numeric(24, 6), nullable=False, server_default="0"),
        sa.Column("xirr", sa.Numeric(14, 8), nullable=True),
        sa.Column("cagr", sa.Numeric(14, 8), nullable=True),
        sa.Column("twr_cumulative", sa.Numeric(14, 8), nullable=True),
        sa.Column("mwr_cumulative", sa.Numeric(14, 8), nullable=True),
        sa.Column("completeness_status", sa.String(16), nullable=False),
        sa.Column("missing_price_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("stale_price_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("missing_fx_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("allocation_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("warnings_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("portfolio_id", "valuation_date", name="uq_portfolio_valuations_portfolio_val_date"),
        sa.ForeignKeyConstraint(["portfolio_id", "user_id"], ["portfolios.id", "portfolios.user_id"], ondelete="RESTRICT", name="fk_portfolio_valuations_portfolio_owner"),
        sa.CheckConstraint("completeness_status IN ('COMPLETE', 'ESTIMATED', 'INCOMPLETE')", name="ck_portfolio_valuations_valid_completeness_status"),
        sa.CheckConstraint("missing_price_count >= 0 AND stale_price_count >= 0 AND missing_fx_count >= 0", name="ck_portfolio_valuations_non_negative_issue_counts"),
        sa.CheckConstraint("char_length(base_currency) = 3 AND base_currency = upper(base_currency)", name="ck_portfolio_valuations_base_currency_iso3"),
    )
    op.create_index("ix_portfolio_valuations_date", "portfolio_valuations", ["user_id", "portfolio_id", sa.text("valuation_date DESC")])

    # 19. reconciliation_records
    op.create_table(
        "reconciliation_records",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("portfolio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("account_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("import_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("instrument_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("financial_instruments.id", ondelete="SET NULL"), nullable=True),
        sa.Column("as_of_date", sa.Date(), nullable=False),
        sa.Column("reconciliation_scope", sa.String(24), nullable=False),
        sa.Column("source_side", sa.String(24), nullable=False),
        sa.Column("ledger_value", sa.Numeric(28, 12), nullable=True),
        sa.Column("external_value", sa.Numeric(28, 12), nullable=True),
        sa.Column("difference", sa.Numeric(28, 12), nullable=True),
        sa.Column("tolerance_used", sa.Numeric(28, 12), nullable=False, server_default="0"),
        sa.Column("unit_or_currency", sa.String(16), nullable=True),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("resolution_txn_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("resolution_notes", sa.Text(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["portfolio_id", "user_id"], ["portfolios.id", "portfolios.user_id"], ondelete="RESTRICT", name="fk_recon_records_portfolio_owner"),
        sa.ForeignKeyConstraint(["account_id", "user_id", "portfolio_id"], ["accounts.id", "accounts.user_id", "accounts.portfolio_id"], ondelete="RESTRICT", name="fk_recon_records_account_owner"),
        sa.ForeignKeyConstraint(["import_id", "user_id", "portfolio_id"], ["external_imports.id", "external_imports.user_id", "external_imports.portfolio_id"], ondelete="RESTRICT", name="fk_recon_records_import_owner"),
        sa.ForeignKeyConstraint(["resolution_txn_id", "user_id", "portfolio_id"], ["transactions.id", "transactions.user_id", "transactions.portfolio_id"], ondelete="RESTRICT", name="fk_recon_records_resolution_txn_owner"),
        sa.CheckConstraint("reconciliation_scope IN ('HOLDING_QTY', 'COST_BASIS', 'CASH_BALANCE', 'MISSING_IN_LEDGER', 'MISSING_IN_EXTERNAL', 'FOLIO_MISMATCH')", name="ck_reconciliation_records_valid_scope"),
        sa.CheckConstraint("source_side IN ('broker_statement', 'cas_cams', 'cas_kfintech', 'cas_nsdl_cdsl', 'manual_check')", name="ck_reconciliation_records_valid_source_side"),
        sa.CheckConstraint("status IN ('MATCHED', 'WITHIN_TOLERANCE', 'DISCREPANCY_OPEN', 'RESOLVED_BY_ADJUSTMENT', 'RESOLVED_BY_IMPORT', 'ACCEPTED_VARIANCE')", name="ck_reconciliation_records_valid_status"),
    )
    op.create_index("ix_recon_open", "reconciliation_records", ["user_id", "portfolio_id", "status"], postgresql_where=sa.text("status = 'DISCREPANCY_OPEN'"))
    op.create_index("ix_recon_import", "reconciliation_records", ["import_id"], postgresql_where=sa.text("import_id IS NOT NULL"))

    # Install PostgreSQL functions and triggers.
    for sql in _SQL_FUNCTIONS:
        op.execute(sql)
    for sql in _SQL_TRIGGERS:
        op.execute(sql)


def downgrade() -> None:
    # Drop triggers before dropping functions/tables.
    op.execute("DROP TRIGGER IF EXISTS trg_txn_fees_reconcile_on_fee ON transaction_fees")
    op.execute("DROP TRIGGER IF EXISTS trg_txn_fees_reconcile_on_entry ON transaction_entries")
    op.execute("DROP TRIGGER IF EXISTS trg_txn_fees_reconcile_on_txn ON transactions")
    op.execute("DROP TRIGGER IF EXISTS trg_txn_entries_balanced_on_entry ON transaction_entries")
    op.execute("DROP TRIGGER IF EXISTS trg_txn_entries_balanced_on_txn ON transactions")
    op.execute("DROP TRIGGER IF EXISTS trg_corporate_actions_bump_version ON corporate_actions")
    op.execute("DROP TRIGGER IF EXISTS trg_external_imports_broker_owner ON external_imports")
    op.execute("DROP TRIGGER IF EXISTS trg_accounts_broker_owner ON accounts")
    op.execute("DROP TRIGGER IF EXISTS trg_dividend_records_immutable ON dividend_records")
    op.execute("DROP TRIGGER IF EXISTS trg_transaction_fees_immutable ON transaction_fees")
    op.execute("DROP TRIGGER IF EXISTS trg_txn_fees_sealed ON transaction_fees")
    op.execute("DROP TRIGGER IF EXISTS trg_transaction_entries_immutable ON transaction_entries")
    op.execute("DROP TRIGGER IF EXISTS trg_txn_entries_sealed ON transaction_entries")
    op.execute("DROP TRIGGER IF EXISTS trg_transactions_immutable ON transactions")
    op.execute("DROP TRIGGER IF EXISTS trg_transactions_force_txid ON transactions")

    op.execute("DROP FUNCTION IF EXISTS riaan_reconcile_txn_fees()")
    op.execute("DROP FUNCTION IF EXISTS riaan_check_txn_balanced()")
    op.execute("DROP FUNCTION IF EXISTS riaan_bump_ca_event_version()")
    op.execute("DROP FUNCTION IF EXISTS riaan_check_broker_conn_owner()")
    op.execute("DROP FUNCTION IF EXISTS riaan_enforce_child_sealed()")
    op.execute("DROP FUNCTION IF EXISTS riaan_reject_ledger_mutation()")
    op.execute("DROP FUNCTION IF EXISTS riaan_force_created_txid()")
    op.execute("DROP FUNCTION IF EXISTS riaan_round_half_even_6(NUMERIC)")

    # Remove circular back-edge FKs before dropping tables.
    op.drop_constraint("fk_transactions_ca_app_owner", "transactions", type_="foreignkey")
    op.drop_constraint("fk_transactions_import_record_owner", "transactions", type_="foreignkey")

    for table in (
        "reconciliation_records",
        "portfolio_valuations",
        "position_snapshots",
        "currency_exchange_rates",
        "price_history",
        "cash_balances",
        "dividend_records",
        "transaction_fees",
        "transaction_entries",
        "corporate_action_applications",
        "import_records",
        "transactions",
        "external_imports",
        "corporate_actions",
        "instrument_identifiers",
        "financial_instruments",
        "asset_categories",
        "accounts",
        "portfolios",
    ):
        op.drop_table(table)
