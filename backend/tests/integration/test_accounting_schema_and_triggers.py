"""Raw-SQL PostgreSQL 16 integration tests for Task 3.2 Rev 4 schema & triggers.

Verifies every approved database invariant directly against PostgreSQL 16:
- Zero floating-point columns across all 19 core accounting tables
- Composite ownership FKs & broker_connection_id ownership triggers
- Closed posting boundary (created_txid xid8 sealing triggers blocking late INSERTs)
- Append-only immutability triggers (UPDATE/DELETE rejected)
- Deferred double-entry balance trigger (multi-leg, multi-currency, base currency)
- Deferred 7-rule fee-journal reconciliation trigger (incl. ₹40+₹40 vs ₹100/₹50, gas, reversals)
- Bi-directional REVERSAL & settlement_status CHECK constraints
- Deferred short-position CHECK (allows_short = false)
- Cash-balance bucket identities (settled, unsettled, unconfirmed, available)
- Corporate-action FOR SHARE lock blocking concurrent UPDATE + event_version bump + applied-event lock
- Partial unique uq_ca_app_one_active allowing retries/reapply
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from tests.conftest import DEFAULT_TEST_DB_URL

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
_TODAY = date(2026, 12, 24)


def _hash(seed: str) -> str:
    return (seed * 64)[:64]


async def _seed_two_users_with_assets(engine: AsyncEngine) -> dict[str, UUID]:
    """Reset accounting + user tables and seed two isolated owners + 2 instruments."""
    u1, u2 = uuid4(), uuid4()
    p1, p2 = uuid4(), uuid4()
    a1, a2, a1_b = uuid4(), uuid4(), uuid4()
    bc1, bc2 = uuid4(), uuid4()
    inst_inr, inst_eth = uuid4(), uuid4()

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE "
                "reconciliation_records, portfolio_valuations, position_snapshots, "
                "price_history, currency_exchange_rates, cash_balances, dividend_records, "
                "transaction_fees, transaction_entries, corporate_action_applications, "
                "import_records, transactions, external_imports, corporate_actions, "
                "instrument_identifiers, financial_instruments, accounts, portfolios, "
                "audit_events, auth_sessions, broker_connections, user_settings, users "
                "RESTART IDENTITY CASCADE"
            )
        )
        for uid, tag in ((u1, "u1"), (u2, "u2")):
            await conn.execute(
                text(
                    "INSERT INTO users (id, email, display_name, password_hash, role, is_active, created_at, updated_at) "
                    "VALUES (:id, :email, :name, '$argon2id$dummy', 'owner', true, NOW(), NOW())"
                ),
                {"id": uid, "email": f"{tag}-{uid}@example.local", "name": tag},
            )
        for pid, uid, name in ((p1, u1, "Core"), (p2, u2, "Other")):
            await conn.execute(
                text(
                    "INSERT INTO portfolios (id, user_id, name, base_currency, is_default, is_active, created_at, updated_at) "
                    "VALUES (:id, :uid, :name, 'INR', true, true, NOW(), NOW())"
                ),
                {"id": pid, "uid": uid, "name": name},
            )
        for aid, uid, pid, label in ((a1, u1, p1, "Groww"), (a1_b, u1, p1, "Zerodha"), (a2, u2, p2, "U2Broker")):
            await conn.execute(
                text(
                    "INSERT INTO accounts (id, user_id, portfolio_id, account_type, institution_name, label, base_currency, is_active, metadata_json, created_at, updated_at) "
                    "VALUES (:id, :uid, :pid, 'demat_equity', 'Broker', :label, 'INR', true, '{}'::jsonb, NOW(), NOW())"
                ),
                {"id": aid, "uid": uid, "pid": pid, "label": label},
            )
        for bcid, uid, label in ((bc1, u1, "U1Conn"), (bc2, u2, "U2Conn")):
            await conn.execute(
                text(
                    "INSERT INTO broker_connections (id, user_id, broker_code, label, access_mode, capabilities, status, metadata_json, created_at, updated_at) "
                    "VALUES (:id, :uid, 'groww', :label, 'read_only', '[]'::jsonb, 'configured', '{}'::jsonb, NOW(), NOW())"
                ),
                {"id": bcid, "uid": uid, "label": label},
            )
        eq_cat = (await conn.execute(text("SELECT id FROM asset_categories WHERE code = 'IN_EQUITY'"))).scalar_one()
        cr_cat = (await conn.execute(text("SELECT id FROM asset_categories WHERE code = 'CRYPTO'"))).scalar_one()
        await conn.execute(
            text(
                "INSERT INTO financial_instruments (id, category_id, canonical_symbol, name, exchange_code, currency, allows_fractional, quantity_scale, valuation_basis, allows_short, is_active, metadata_json, created_at, updated_at) "
                "VALUES (:id, :cat, 'INFY', 'Infosys Ltd', 'NSE', 'INR', false, 0, 'market_close', false, true, '{}'::jsonb, NOW(), NOW())"
            ),
            {"id": inst_inr, "cat": eq_cat},
        )
        await conn.execute(
            text(
                "INSERT INTO financial_instruments (id, category_id, canonical_symbol, name, exchange_code, currency, allows_fractional, quantity_scale, valuation_basis, allows_short, is_active, metadata_json, created_at, updated_at) "
                "VALUES (:id, :cat, 'ETH', 'Ethereum', 'CRYPTO', 'INR', true, 12, 'spot_24x7', false, true, '{}'::jsonb, NOW(), NOW())"
            ),
            {"id": inst_eth, "cat": cr_cat},
        )
    return {
        "u1": u1, "u2": u2, "p1": p1, "p2": p2,
        "a1": a1, "a1_b": a1_b, "a2": a2,
        "bc1": bc1, "bc2": bc2,
        "inst_inr": inst_inr, "inst_eth": inst_eth,
    }


async def test_zero_float_columns_and_round_half_even_sql_helper(db_engine: AsyncEngine) -> None:
    async with db_engine.connect() as conn:
        float_cols = (
            await conn.execute(
                text(
                    "SELECT table_name, column_name, data_type "
                    "FROM information_schema.columns "
                    "WHERE table_schema = 'public' "
                    "  AND data_type IN ('real', 'double precision', 'float')"
                )
            )
        ).all()
        assert float_cols == []

        # Verify riaan_round_half_even_6 matches Python ROUND_HALF_EVEN on exact half-ties.
        cases = [
            ("0.0000005", Decimal("0.000000")),
            ("0.0000015", Decimal("0.000002")),
            ("0.0000025", Decimal("0.000002")),
            ("12.3456785", Decimal("12.345678")),
            ("12.3456795", Decimal("12.345680")),
            ("-0.0000015", Decimal("-0.000002")),
        ]
        for raw, expected in cases:
            got = (await conn.execute(text("SELECT riaan_round_half_even_6(CAST(:v AS NUMERIC))"), {"v": raw})).scalar_one()
            assert got == expected, f"Expected {expected} for {raw}, got {got}"


async def test_composite_ownership_fks_and_broker_owner_triggers(db_engine: AsyncEngine) -> None:
    s = await _seed_two_users_with_assets(db_engine)

    # 1. User 2 account pointing to User 1 portfolio MUST fail FK.
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO accounts (id, user_id, portfolio_id, account_type, institution_name, label, base_currency, is_active, metadata_json, created_at, updated_at) "
                    "VALUES (:id, :u2, :p1, 'demat_equity', 'X', 'Cross', 'INR', true, '{}'::jsonb, NOW(), NOW())"
                ),
                {"id": uuid4(), "u2": s["u2"], "p1": s["p1"]},
            )

    # 2. Account for User 1 referencing User 2 broker_connection_id MUST fail trigger.
    with pytest.raises(DBAPIError, match="Cross-user broker_connection_id"):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO accounts (id, user_id, portfolio_id, broker_connection_id, account_type, institution_name, label, base_currency, is_active, metadata_json, created_at, updated_at) "
                    "VALUES (:id, :u1, :p1, :bc2, 'demat_equity', 'X', 'BadBC', 'INR', true, '{}'::jsonb, NOW(), NOW())"
                ),
                {"id": uuid4(), "u1": s["u1"], "p1": s["p1"], "bc2": s["bc2"]},
            )

    # 3. external_imports for User 1 referencing User 2 broker_connection_id MUST fail trigger.
    with pytest.raises(DBAPIError, match="Cross-user broker_connection_id"):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO external_imports (id, user_id, portfolio_id, broker_connection_id, source_type, file_sha256, file_size_bytes, parser_version, status, created_at, updated_at) "
                    "VALUES (:id, :u1, :p1, :bc2, 'broker_sync', :sha, 10, 'v1', 'UPLOADED', NOW(), NOW())"
                ),
                {"id": uuid4(), "u1": s["u1"], "p1": s["p1"], "bc2": s["bc2"], "sha": _hash("1")},
            )

    # 4. Transaction with User 1 user_id/portfolio_id referencing User 2 account_id MUST fail FK.
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, dedup_hash, metadata_json, created_at) "
                    "VALUES (:id, :u1, :p1, :a2, 'DEPOSIT', 'posted', :d, 'UNCONFIRMED', :ts, 1, 'INR', 1, 'INR', 100, 0, 0, 0, 0, 100, true, 'manual', false, :h, '{}'::jsonb, NOW())"
                ),
                {"id": uuid4(), "u1": s["u1"], "p1": s["p1"], "a2": s["a2"], "d": _TODAY, "ts": _NOW, "h": _hash("a")},
            )

    # 5. cash_balances, position_snapshots, portfolio_valuations, reconciliation_records cross-owner FKs.
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO cash_balances (id, user_id, portfolio_id, account_id, currency, as_of_date, recomputed_at) "
                    "VALUES (:id, :u1, :p1, :a2, 'INR', :d, NOW())"
                ),
                {"id": uuid4(), "u1": s["u1"], "p1": s["p1"], "a2": s["a2"], "d": _TODAY},
            )
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO portfolio_valuations (id, user_id, portfolio_id, valuation_date, base_currency, valued_market_value, total_invested_net, total_cost_basis, completeness_status, computed_at) "
                    "VALUES (:id, :u1, :p2, :d, 'INR', 0, 0, 0, 'COMPLETE', NOW())"
                ),
                {"id": uuid4(), "u1": s["u1"], "p2": s["p2"], "d": _TODAY},
            )


async def test_closed_posting_boundary_sealing_and_immutability(db_engine: AsyncEngine) -> None:
    s = await _seed_two_users_with_assets(db_engine)
    txn_id, e1, e2 = uuid4(), uuid4(), uuid4()

    # Valid deposit transaction with forged created_txid=1 -> trigger must overwrite with real xid8!
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, dedup_hash, metadata_json, created_txid, created_at) "
                "VALUES (:id, :u1, :p1, :a1, 'DEPOSIT', 'posted', :d, :d, 'CONFIRMED', :ts, 1, 'INR', 1, 'INR', 1000, 0, 0, 0, 0, 1000, true, 'manual', false, :h, '{}'::jsonb, '1'::xid8, NOW())"
            ),
            {"id": txn_id, "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY, "ts": _NOW, "h": _hash("d")},
        )
        stored_txid = (await conn.execute(text("SELECT created_txid::text FROM transactions WHERE id = :id"), {"id": txn_id})).scalar_one()
        curr_txid = (await conn.execute(text("SELECT pg_current_xact_id()::text"))).scalar_one()
        assert stored_txid == curr_txid and stored_txid != "1"

        await conn.execute(
            text(
                "INSERT INTO transaction_entries (id, transaction_id, line_no, entry_account_type, direction, quantity, amount, capitalized_fee_amount, capitalized_fee_base_amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                "VALUES (:e1, :tid, 1, 'CASH', 'DEBIT', 0, 1000, 0, 0, 'INR', 1, 1000, 'INR', NOW()), "
                "       (:e2, :tid, 2, 'EXTERNAL_CAPITAL', 'CREDIT', 0, 1000, 0, 0, 'INR', 1, 1000, 'INR', NOW())"
            ),
            {"e1": e1, "e2": e2, "tid": txn_id},
        )

    # B2: Post-commit balanced raw SQL INSERT into existing committed transaction MUST be REJECTED!
    with pytest.raises(DBAPIError, match="sealed"):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO transaction_entries (id, transaction_id, line_no, entry_account_type, direction, quantity, amount, capitalized_fee_amount, capitalized_fee_base_amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                    "VALUES (:e3, :tid, 3, 'CASH', 'DEBIT', 0, 50, 0, 0, 'INR', 1, 50, 'INR', NOW()), "
                    "       (:e4, :tid, 4, 'EXTERNAL_CAPITAL', 'CREDIT', 0, 50, 0, 0, 'INR', 1, 50, 'INR', NOW())"
                ),
                {"e3": uuid4(), "e4": uuid4(), "tid": txn_id},
            )

    # B2: Post-commit raw SQL INSERT into transaction_fees MUST be REJECTED!
    with pytest.raises(DBAPIError, match="sealed"):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO transaction_fees (id, transaction_id, journal_entry_id, fee_type, is_tax, capitalized_in_cost, amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                    "VALUES (:fid, :tid, :eid, 'BROKERAGE', false, false, 0, 'INR', 1, 0, 'INR', NOW())"
                ),
                {"fid": uuid4(), "tid": txn_id, "eid": e1},
            )

    # UPDATE and DELETE rejected on transactions and transaction_entries.
    with pytest.raises(DBAPIError, match="immutable"):
        async with db_engine.begin() as conn:
            await conn.execute(text("UPDATE transactions SET notes = 'tamper' WHERE id = :id"), {"id": txn_id})
    with pytest.raises(DBAPIError, match="immutable"):
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM transaction_entries WHERE id = :id"), {"id": e1})


async def test_balance_and_all_seven_fee_journal_rules(db_engine: AsyncEngine) -> None:
    s = await _seed_two_users_with_assets(db_engine)

    # 1. Unbalanced transaction MUST fail at COMMIT.
    with pytest.raises(DBAPIError, match="unbalanced"):
        async with db_engine.begin() as conn:
            tid = uuid4()
            await conn.execute(
                text(
                    "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, dedup_hash, metadata_json, created_at) "
                    "VALUES (:tid, :u1, :p1, :a1, 'DEPOSIT', 'posted', :d, 'UNCONFIRMED', :ts, 1, 'INR', 1, 'INR', 100, 0, 0, 0, 0, 100, true, 'manual', false, :h, '{}'::jsonb, NOW())"
                ),
                {"tid": tid, "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY, "ts": _NOW, "h": _hash("b")},
            )
            await conn.execute(
                text(
                    "INSERT INTO transaction_entries (id, transaction_id, line_no, entry_account_type, direction, quantity, amount, capitalized_fee_amount, capitalized_fee_base_amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                    "VALUES (:e1, :tid, 1, 'CASH', 'DEBIT', 0, 100, 0, 0, 'INR', 1, 100, 'INR', NOW()), "
                    "       (:e2, :tid, 2, 'EXTERNAL_CAPITAL', 'CREDIT', 0, 99, 0, 0, 'INR', 1, 99, 'INR', NOW())"
                ),
                {"e1": uuid4(), "e2": uuid4(), "tid": tid},
            )

    # 2. Aggregate capitalized fee check: two ₹40 fees vs capitalized_fee_amount = ₹100 MUST FAIL!
    with pytest.raises(DBAPIError, match="capitalized fee totals"):
        async with db_engine.begin() as conn:
            tid, e_asset, e_cash = uuid4(), uuid4(), uuid4()
            await conn.execute(
                text(
                    "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, dedup_hash, metadata_json, created_at) "
                    "VALUES (:tid, :u1, :p1, :a1, 'BUY', 'posted', :d, 'UNCONFIRMED', :ts, 2, 'INR', 1, 'INR', 20, 80, 0, 80, 0, 100, false, 'manual', false, :h, '{}'::jsonb, NOW())"
                ),
                {"tid": tid, "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY, "ts": _NOW, "h": _hash("c")},
            )
            await conn.execute(
                text(
                    "INSERT INTO transaction_entries (id, transaction_id, line_no, entry_account_type, instrument_id, direction, quantity, amount, capitalized_fee_amount, capitalized_fee_base_amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                    "VALUES (:ea, :tid, 1, 'ASSET_POSITION', :inst, 'DEBIT', 1, 100, 100, 100, 'INR', 1, 100, 'INR', NOW()), "
                    "       (:ec, :tid, 2, 'CASH', NULL, 'CREDIT', 0, 100, 0, 0, 'INR', 1, 100, 'INR', NOW())"
                ),
                {"ea": e_asset, "ec": e_cash, "tid": tid, "inst": s["inst_inr"]},
            )
            await conn.execute(
                text(
                    "INSERT INTO transaction_fees (id, transaction_id, journal_entry_id, fee_type, is_tax, capitalized_in_cost, amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                    "VALUES (:f1, :tid, :ea, 'BROKERAGE', false, true, 40, 'INR', 1, 40, 'INR', NOW()), "
                    "       (:f2, :tid, :ea, 'STAMP_DUTY', false, true, 40, 'INR', 1, 40, 'INR', NOW())"
                ),
                {"f1": uuid4(), "f2": uuid4(), "tid": tid, "ea": e_asset},
            )

    # 3. Same two ₹40 fees with exact capitalized_fee_amount = ₹80 PASSES + exact REVERSAL mirror PASSES!
    orig_tid, orig_f1, orig_f2 = uuid4(), uuid4(), uuid4()
    async with db_engine.begin() as conn:
        ea, ec = uuid4(), uuid4()
        await conn.execute(
            text(
                "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, dedup_hash, metadata_json, created_at) "
                "VALUES (:tid, :u1, :p1, :a1, 'BUY', 'posted', :d, :sd, 'INFERRED_CALENDAR', :ts, 3, 'INR', 1, 'INR', 20, 80, 0, 80, 0, 100, false, 'manual', false, :h, '{}'::jsonb, NOW())"
            ),
            {"tid": orig_tid, "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY, "sd": date(2026, 12, 28), "ts": _NOW, "h": _hash("e")},
        )
        await conn.execute(
            text(
                "INSERT INTO transaction_entries (id, transaction_id, line_no, entry_account_type, instrument_id, direction, quantity, amount, capitalized_fee_amount, capitalized_fee_base_amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                "VALUES (:ea, :tid, 1, 'ASSET_POSITION', :inst, 'DEBIT', 1, 100, 80, 80, 'INR', 1, 100, 'INR', NOW()), "
                "       (:ec, :tid, 2, 'CASH', NULL, 'CREDIT', 0, 100, 0, 0, 'INR', 1, 100, 'INR', NOW())"
            ),
            {"ea": ea, "ec": ec, "tid": orig_tid, "inst": s["inst_inr"]},
        )
        await conn.execute(
            text(
                "INSERT INTO transaction_fees (id, transaction_id, journal_entry_id, fee_type, is_tax, capitalized_in_cost, amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                "VALUES (:f1, :tid, :ea, 'BROKERAGE', false, true, 40, 'INR', 1, 40, 'INR', NOW()), "
                "       (:f2, :tid, :ea, 'STAMP_DUTY', false, true, 40, 'INR', 1, 40, 'INR', NOW())"
            ),
            {"f1": orig_f1, "f2": orig_f2, "tid": orig_tid, "ea": ea},
        )

    # Reversal missing one mirrored fee MUST fail at COMMIT.
    with pytest.raises(DBAPIError, match="mirrored 1 fees"):
        async with db_engine.begin() as conn:
            rtid, rea, rec = uuid4(), uuid4(), uuid4()
            await conn.execute(
                text(
                    "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, reverses_txn_id, notes, dedup_hash, metadata_json, created_at) "
                    "VALUES (:tid, :u1, :p1, :a1, 'REVERSAL', 'posted', :d, :sd, 'INFERRED_CALENDAR', :ts, 4, 'INR', 1, 'INR', 20, 40, 0, 40, 0, 100, false, 'system_reversal', true, :orig, 'fix', :h, '{}'::jsonb, NOW())"
                ),
                {"tid": rtid, "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY, "sd": date(2026, 12, 28), "ts": _NOW, "orig": orig_tid, "h": _hash("f")},
            )
            await conn.execute(
                text(
                    "INSERT INTO transaction_entries (id, transaction_id, line_no, entry_account_type, instrument_id, direction, quantity, amount, capitalized_fee_amount, capitalized_fee_base_amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                    "VALUES (:ea, :tid, 1, 'ASSET_POSITION', :inst, 'CREDIT', 1, 100, 40, 40, 'INR', 1, 100, 'INR', NOW()), "
                    "       (:ec, :tid, 2, 'CASH', NULL, 'DEBIT', 0, 100, 0, 0, 'INR', 1, 100, 'INR', NOW())"
                ),
                {"ea": rea, "ec": rec, "tid": rtid, "inst": s["inst_inr"]},
            )
            await conn.execute(
                text(
                    "INSERT INTO transaction_fees (id, transaction_id, journal_entry_id, reverses_fee_id, fee_type, is_tax, capitalized_in_cost, amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                    "VALUES (:f1, :tid, :ea, :rf1, 'BROKERAGE', false, true, 40, 'INR', 1, 40, 'INR', NOW())"
                ),
                {"f1": uuid4(), "tid": rtid, "ea": rea, "rf1": orig_f1},
            )

    # 4. Unitemized EXPENSE_FEE entry without fee row MUST fail at COMMIT.
    with pytest.raises(DBAPIError, match="do not match linked fees"):
        async with db_engine.begin() as conn:
            tid = uuid4()
            await conn.execute(
                text(
                    "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, dedup_hash, metadata_json, created_at) "
                    "VALUES (:tid, :u1, :p1, :a1, 'FEES', 'posted', :d, 'UNCONFIRMED', :ts, 5, 'INR', 1, 'INR', 0, 0, 0, 0, 0, 25, false, 'manual', false, :h, '{}'::jsonb, NOW())"
                ),
                {"tid": tid, "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY, "ts": _NOW, "h": _hash("g")},
            )
            await conn.execute(
                text(
                    "INSERT INTO transaction_entries (id, transaction_id, line_no, entry_account_type, direction, quantity, amount, capitalized_fee_amount, capitalized_fee_base_amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                    "VALUES (:e1, :tid, 1, 'EXPENSE_FEE', 'DEBIT', 0, 25, 0, 0, 'INR', 1, 25, 'INR', NOW()), "
                    "       (:e2, :tid, 2, 'CASH', 'CREDIT', 0, 25, 0, 0, 'INR', 1, 25, 'INR', NOW())"
                ),
                {"e1": uuid4(), "e2": uuid4(), "tid": tid},
            )

    # 5. Crypto gas fee without matching CREDIT ASSET_POSITION (ETH, 0.002) MUST fail; with it PASSES!
    with pytest.raises(DBAPIError, match="Crypto gas fee"):
        async with db_engine.begin() as conn:
            tid, e_fee, e_cash = uuid4(), uuid4(), uuid4()
            await conn.execute(
                text(
                    "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, dedup_hash, metadata_json, created_at) "
                    "VALUES (:tid, :u1, :p1, :a1, 'FEES', 'posted', :d, 'UNCONFIRMED', :ts, 6, 'INR', 1, 'INR', 0, 500, 0, 500, 0, 500, false, 'manual', false, :h, '{}'::jsonb, NOW())"
                ),
                {"tid": tid, "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY, "ts": _NOW, "h": _hash("h")},
            )
            await conn.execute(
                text(
                    "INSERT INTO transaction_entries (id, transaction_id, line_no, entry_account_type, direction, quantity, amount, capitalized_fee_amount, capitalized_fee_base_amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                    "VALUES (:e1, :tid, 1, 'EXPENSE_FEE', 'DEBIT', 0, 500, 0, 0, 'INR', 1, 500, 'INR', NOW()), "
                    "       (:e2, :tid, 2, 'CASH', 'CREDIT', 0, 500, 0, 0, 'INR', 1, 500, 'INR', NOW())"
                ),
                {"e1": e_fee, "e2": e_cash, "tid": tid},
            )
            await conn.execute(
                text(
                    "INSERT INTO transaction_fees (id, transaction_id, journal_entry_id, fee_type, is_tax, capitalized_in_cost, amount, currency, fx_rate_to_base, base_amount, base_currency, fee_instrument_id, fee_instrument_qty, created_at) "
                    "VALUES (:fid, :tid, :e1, 'NETWORK_GAS_FEE', false, false, 500, 'INR', 1, 500, 'INR', :eth, 0.002, NOW())"
                ),
                {"fid": uuid4(), "tid": tid, "e1": e_fee, "eth": s["inst_eth"]},
            )

    async with db_engine.begin() as conn:
        tid, e_fee, e_eth, e_gain = uuid4(), uuid4(), uuid4(), uuid4()
        await conn.execute(
            text(
                "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, dedup_hash, metadata_json, created_at) "
                "VALUES (:tid, :u1, :p1, :a1, 'FEES', 'posted', :d, :d, 'CONFIRMED', :ts, 7, 'INR', 1, 'INR', 0, 500, 0, 500, 0, 500, false, 'manual', false, :h, '{}'::jsonb, NOW())"
            ),
            {"tid": tid, "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY, "ts": _NOW, "h": _hash("i")},
        )
        await conn.execute(
            text(
                "INSERT INTO transaction_entries (id, transaction_id, line_no, entry_account_type, instrument_id, direction, quantity, amount, capitalized_fee_amount, capitalized_fee_base_amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                "VALUES (:e1, :tid, 1, 'EXPENSE_FEE', NULL, 'DEBIT', 0, 500, 0, 0, 'INR', 1, 500, 'INR', NOW()), "
                "       (:e2, :tid, 2, 'ASSET_POSITION', :eth, 'CREDIT', 0.002, 400, 0, 0, 'INR', 1, 400, 'INR', NOW()), "
                "       (:e3, :tid, 3, 'REALIZED_GAIN_LOSS', NULL, 'CREDIT', 0, 100, 0, 0, 'INR', 1, 100, 'INR', NOW())"
            ),
            {"e1": e_fee, "e2": e_eth, "e3": e_gain, "tid": tid, "eth": s["inst_eth"]},
        )
        await conn.execute(
            text(
                "INSERT INTO transaction_fees (id, transaction_id, journal_entry_id, fee_type, is_tax, capitalized_in_cost, amount, currency, fx_rate_to_base, base_amount, base_currency, fee_instrument_id, fee_instrument_qty, created_at) "
                "VALUES (:fid, :tid, :e1, 'NETWORK_GAS_FEE', false, false, 500, 'INR', 1, 500, 'INR', :eth, 0.002, NOW())"
            ),
            {"fid": uuid4(), "tid": tid, "e1": e_fee, "eth": s["inst_eth"]},
        )


async def test_check_constraints_short_settlement_reversal_and_cash_identities(db_engine: AsyncEngine) -> None:
    s = await _seed_two_users_with_assets(db_engine)
    eq_cat = None
    async with db_engine.connect() as conn:
        eq_cat = (await conn.execute(text("SELECT id FROM asset_categories WHERE code = 'IN_EQUITY'"))).scalar_one()

    # allows_short = true MUST fail.
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO financial_instruments (id, category_id, canonical_symbol, name, exchange_code, currency, allows_fractional, quantity_scale, valuation_basis, allows_short, is_active, metadata_json, created_at, updated_at) "
                    "VALUES (:id, :cat, 'SHORTX', 'Bad', 'NSE', 'INR', false, 0, 'market_close', true, true, '{}'::jsonb, NOW(), NOW())"
                ),
                {"id": uuid4(), "cat": eq_cat},
            )

    # UNCONFIRMED with non-NULL settlement_date MUST fail.
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, dedup_hash, metadata_json, created_at) "
                    "VALUES (:id, :u1, :p1, :a1, 'DEPOSIT', 'posted', :d, :d, 'UNCONFIRMED', :ts, 1, 'INR', 1, 'INR', 10, 0, 0, 0, 0, 10, true, 'manual', false, :h, '{}'::jsonb, NOW())"
                ),
                {"id": uuid4(), "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY, "ts": _NOW, "h": _hash("s")},
            )

    # Bi-directional REVERSAL mismatch (txn_type='BUY' with is_reversal=true) MUST fail.
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, dedup_hash, metadata_json, created_at) "
                    "VALUES (:id, :u1, :p1, :a1, 'BUY', 'posted', :d, 'UNCONFIRMED', :ts, 2, 'INR', 1, 'INR', 10, 0, 0, 0, 0, 10, false, 'manual', true, :h, '{}'::jsonb, NOW())"
                ),
                {"id": uuid4(), "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY, "ts": _NOW, "h": _hash("r")},
            )

    # cash_balances identity mismatch MUST fail.
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO cash_balances (id, user_id, portfolio_id, account_id, currency, trade_date_balance, settled_balance, unsettled_receivable, unsettled_payable, unsettled_balance, unconfirmed_receivable, unconfirmed_payable, unconfirmed_balance, available_balance, as_of_date, recomputed_at) "
                    "VALUES (:id, :u1, :p1, :a1, 'INR', 999, 100, 50, 20, 30, 10, 0, 10, 80, :d, NOW())"
                ),
                {"id": uuid4(), "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY},
            )


async def test_corporate_action_for_share_lock_event_version_and_partial_unique(db_engine: AsyncEngine) -> None:
    s = await _seed_two_users_with_assets(db_engine)
    ca_id = uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO corporate_actions (id, instrument_id, action_type, ex_date, ratio_numerator, ratio_denominator, source_type, external_event_key, event_status, event_version, metadata_json, created_at, updated_at) "
                "VALUES (:id, :inst, 'BONUS', :d, 1, 1, 'manual', 'evt-1', 'verified', 1, '{}'::jsonb, NOW(), NOW())"
            ),
            {"id": ca_id, "inst": s["inst_inr"], "d": _TODAY},
        )

    # B1: Conn 1 holds FOR SHARE; Conn 2 UPDATE with lock_timeout='200ms' MUST block and raise!
    eng2 = create_async_engine(DEFAULT_TEST_DB_URL, pool_size=1, max_overflow=0)
    try:
        ready = asyncio.Event()
        release = asyncio.Event()

        async def holder() -> None:
            async with db_engine.begin() as c1:
                await c1.execute(text("SELECT id FROM corporate_actions WHERE id = :id FOR SHARE"), {"id": ca_id})
                ready.set()
                await release.wait()

        task = asyncio.create_task(holder())
        await ready.wait()

        with pytest.raises(DBAPIError, match="lock timeout"):
            async with eng2.begin() as c2:
                await c2.execute(text("SET LOCAL lock_timeout = '200ms'"))
                await c2.execute(text("UPDATE corporate_actions SET ratio_numerator = 2 WHERE id = :id"), {"id": ca_id})

        release.set()
        await task

        # Once Conn 1 releases, Conn 2 edit succeeds and bumps event_version 1 -> 2.
        async with eng2.begin() as c2:
            await c2.execute(text("UPDATE corporate_actions SET ratio_numerator = 2 WHERE id = :id"), {"id": ca_id})
            ver = (await c2.execute(text("SELECT event_version FROM corporate_actions WHERE id = :id"), {"id": ca_id})).scalar_one()
            assert ver == 2
    finally:
        await eng2.dispose()

    # Partial unique uq_ca_app_one_active allows FAILED + APPLIED, blocks two active rows.
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO corporate_action_applications (id, corporate_action_id, user_id, portfolio_id, account_id, application_seq, idempotency_key, application_status, applied_at, created_at, updated_at) "
                "VALUES (:id1, :ca, :u1, :p1, :a1, 1, :k1, 'FAILED', NULL, NOW(), NOW()), "
                "       (:id2, :ca, :u1, :p1, :a1, 2, :k2, 'APPLIED', NOW(), NOW(), NOW())"
            ),
            {"id1": uuid4(), "id2": uuid4(), "ca": ca_id, "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "k1": _hash("1"), "k2": _hash("2")},
        )

    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO corporate_action_applications (id, corporate_action_id, user_id, portfolio_id, account_id, application_seq, idempotency_key, application_status, created_at, updated_at) "
                    "VALUES (:id3, :ca, :u1, :p1, :a1, 3, :k3, 'PENDING', NOW(), NOW())"
                ),
                {"id3": uuid4(), "ca": ca_id, "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "k3": _hash("3")},
            )

    # Economic parameter edit on corporate_actions after APPLIED row exists MUST fail!
    with pytest.raises(DBAPIError, match="Cannot edit economic parameters"):
        async with db_engine.begin() as conn:
            await conn.execute(text("UPDATE corporate_actions SET ratio_numerator = 3 WHERE id = :id"), {"id": ca_id})

    # Marking event_status = 'superseded' IS allowed without touching economic parameters.
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE corporate_actions SET event_status = 'superseded' WHERE id = :id"), {"id": ca_id})
        status_val, ver_val = (
            await conn.execute(text("SELECT event_status, event_version FROM corporate_actions WHERE id = :id"), {"id": ca_id})
        ).one()
        assert status_val == "superseded" and ver_val == 3


async def test_txn_rejects_entries_with_uniform_wrong_base_currency(db_engine: AsyncEngine) -> None:
    """Deferred balance trigger MUST reject entries whose base_currency differs from parent transaction."""
    s = await _seed_two_users_with_assets(db_engine)
    with pytest.raises(DBAPIError, match="base_currency USD \\(expected INR\\)"):
        async with db_engine.begin() as conn:
            tid = uuid4()
            await conn.execute(
                text(
                    "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, dedup_hash, metadata_json, created_at) "
                    "VALUES (:tid, :u1, :p1, :a1, 'DEPOSIT', 'posted', :d, 'UNCONFIRMED', :ts, 1, 'INR', 1, 'INR', 100, 0, 0, 0, 0, 100, true, 'manual', false, :h, '{}'::jsonb, NOW())"
                ),
                {"tid": tid, "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY, "ts": _NOW, "h": _hash("m")},
            )
            await conn.execute(
                text(
                    "INSERT INTO transaction_entries (id, transaction_id, line_no, entry_account_type, direction, quantity, amount, capitalized_fee_amount, capitalized_fee_base_amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                    "VALUES (:e1, :tid, 1, 'CASH', 'DEBIT', 0, 100, 0, 0, 'INR', 1, 100, 'USD', NOW()), "
                    "       (:e2, :tid, 2, 'EXTERNAL_CAPITAL', 'CREDIT', 0, 100, 0, 0, 'INR', 1, 100, 'USD', NOW())"
                ),
                {"e1": uuid4(), "e2": uuid4(), "tid": tid},
            )


async def test_txn_rejects_entries_with_mixed_base_currencies(db_engine: AsyncEngine) -> None:
    """Deferred balance trigger MUST reject transactions with mixed entry base_currency values."""
    s = await _seed_two_users_with_assets(db_engine)
    with pytest.raises(DBAPIError, match="base_currency USD \\(expected INR\\)"):
        async with db_engine.begin() as conn:
            tid = uuid4()
            await conn.execute(
                text(
                    "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, dedup_hash, metadata_json, created_at) "
                    "VALUES (:tid, :u1, :p1, :a1, 'DEPOSIT', 'posted', :d, 'UNCONFIRMED', :ts, 2, 'INR', 1, 'INR', 100, 0, 0, 0, 0, 100, true, 'manual', false, :h, '{}'::jsonb, NOW())"
                ),
                {"tid": tid, "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY, "ts": _NOW, "h": _hash("n")},
            )
            await conn.execute(
                text(
                    "INSERT INTO transaction_entries (id, transaction_id, line_no, entry_account_type, direction, quantity, amount, capitalized_fee_amount, capitalized_fee_base_amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                    "VALUES (:e1, :tid, 1, 'CASH', 'DEBIT', 0, 100, 0, 0, 'INR', 1, 100, 'INR', NOW()), "
                    "       (:e2, :tid, 2, 'EXTERNAL_CAPITAL', 'CREDIT', 0, 100, 0, 0, 'INR', 1, 100, 'USD', NOW())"
                ),
                {"e1": uuid4(), "e2": uuid4(), "tid": tid},
            )


async def test_txn_allows_foreign_currency_entries_and_rejects_fee_base_currency_mismatch(db_engine: AsyncEngine) -> None:
    """Foreign-currency entries sharing parent base_currency='INR' pass; mismatched fee base_currency fails."""
    s = await _seed_two_users_with_assets(db_engine)

    # Valid foreign-currency (USD) transaction with base_currency='INR' on both header and entries.
    async with db_engine.begin() as conn:
        tid = uuid4()
        await conn.execute(
            text(
                "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, dedup_hash, metadata_json, created_at) "
                "VALUES (:tid, :u1, :p1, :a1, 'DEPOSIT', 'posted', :d, 'UNCONFIRMED', :ts, 3, 'USD', 84.5, 'INR', 10, 0, 0, 0, 0, 10, true, 'manual', false, :h, '{}'::jsonb, NOW())"
            ),
            {"tid": tid, "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY, "ts": _NOW, "h": _hash("o")},
        )
        await conn.execute(
            text(
                "INSERT INTO transaction_entries (id, transaction_id, line_no, entry_account_type, direction, quantity, amount, capitalized_fee_amount, capitalized_fee_base_amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                "VALUES (:e1, :tid, 1, 'CASH', 'DEBIT', 0, 10, 0, 0, 'USD', 84.5, 845, 'INR', NOW()), "
                "       (:e2, :tid, 2, 'EXTERNAL_CAPITAL', 'CREDIT', 0, 10, 0, 0, 'USD', 84.5, 845, 'INR', NOW())"
            ),
            {"e1": uuid4(), "e2": uuid4(), "tid": tid},
        )

    # Fee with base_currency='USD' linked to a base_currency='INR' journal entry MUST fail reconciliation.
    with pytest.raises(DBAPIError, match="currency mismatch"):
        async with db_engine.begin() as conn:
            tid, e1, e2, e3 = uuid4(), uuid4(), uuid4(), uuid4()
            await conn.execute(
                text(
                    "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, dedup_hash, metadata_json, created_at) "
                    "VALUES (:tid, :u1, :p1, :a1, 'DEPOSIT', 'posted', :d, 'UNCONFIRMED', :ts, 4, 'USD', 84.5, 'INR', 10, 1, 0, 84.5, 0, 9, true, 'manual', false, :h, '{}'::jsonb, NOW())"
                ),
                {"tid": tid, "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY, "ts": _NOW, "h": _hash("p")},
            )
            await conn.execute(
                text(
                    "INSERT INTO transaction_entries (id, transaction_id, line_no, entry_account_type, direction, quantity, amount, capitalized_fee_amount, capitalized_fee_base_amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                    "VALUES (:e1, :tid, 1, 'CASH', 'DEBIT', 0, 9, 0, 0, 'USD', 84.5, 760.5, 'INR', NOW()), "
                    "       (:e2, :tid, 2, 'EXPENSE_FEE', 'DEBIT', 0, 1, 0, 0, 'USD', 84.5, 84.5, 'INR', NOW()), "
                    "       (:e3, :tid, 3, 'EXTERNAL_CAPITAL', 'CREDIT', 0, 10, 0, 0, 'USD', 84.5, 845, 'INR', NOW())"
                ),
                {"e1": e1, "e2": e2, "e3": e3, "tid": tid},
            )
            await conn.execute(
                text(
                    "INSERT INTO transaction_fees (id, transaction_id, journal_entry_id, fee_type, is_tax, capitalized_in_cost, amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                    "VALUES (:fid, :tid, :e2, 'BROKERAGE', false, false, 1, 'USD', 1, 1, 'USD', NOW())"
                ),
                {"fid": uuid4(), "tid": tid, "e2": e2},
            )


async def test_txn_rejects_cancelling_distinct_wrong_base_currencies(db_engine: AsyncEngine) -> None:
    """Deferred trigger MUST reject entries with distinct wrong base_currency values (USD/EUR/GBP) even when base_amount cancels to zero."""
    s = await _seed_two_users_with_assets(db_engine)
    with pytest.raises(DBAPIError, match=r"base_currency (USD|EUR|GBP) \(expected INR\)"):
        async with db_engine.begin() as conn:
            tid = uuid4()
            await conn.execute(
                text(
                    "INSERT INTO transactions (id, user_id, portfolio_id, account_id, txn_type, status, trade_date, settlement_status, effective_at, sequence_no, currency, fx_rate_to_base, base_currency, gross_amount, total_fees, total_taxes, total_fees_base, total_taxes_base, net_amount, is_external_cash_flow, source_type, is_reversal, dedup_hash, metadata_json, created_at) "
                    "VALUES (:tid, :u1, :p1, :a1, 'DEPOSIT', 'posted', :d, 'UNCONFIRMED', :ts, 5, 'INR', 1, 'INR', 100, 0, 0, 0, 0, 100, true, 'manual', false, :h, '{}'::jsonb, NOW())"
                ),
                {"tid": tid, "u1": s["u1"], "p1": s["p1"], "a1": s["a1"], "d": _TODAY, "ts": _NOW, "h": _hash("q")},
            )
            await conn.execute(
                text(
                    "INSERT INTO transaction_entries (id, transaction_id, line_no, entry_account_type, direction, quantity, amount, capitalized_fee_amount, capitalized_fee_base_amount, currency, fx_rate_to_base, base_amount, base_currency, created_at) "
                    "VALUES (:e1, :tid, 1, 'CASH', 'DEBIT', 0, 100, 0, 0, 'INR', 1, 100, 'USD', NOW()), "
                    "       (:e2, :tid, 2, 'EXTERNAL_CAPITAL', 'CREDIT', 0, 40, 0, 0, 'INR', 1, 40, 'EUR', NOW()), "
                    "       (:e3, :tid, 3, 'EXTERNAL_CAPITAL', 'CREDIT', 0, 60, 0, 0, 'INR', 1, 60, 'GBP', NOW())"
                ),
                {"e1": uuid4(), "e2": uuid4(), "e3": uuid4(), "tid": tid},
            )
