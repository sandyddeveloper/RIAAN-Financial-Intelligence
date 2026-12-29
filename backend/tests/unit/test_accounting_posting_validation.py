"""Offline unit tests for Phase 2 transaction validation, idempotency hashing, and reversal helpers."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.accounting.errors import (
    AccountingError,
    CurrencyMismatchError,
    DuplicateTransactionError,
    FeeJournalMismatchError,
    InvalidFinancialValueError,
    UnbalancedJournalError,
)
from app.accounting.services.commands import FeeInput, JournalLegInput, PostTransactionCommand
from app.accounting.services.reversal_service import _reversal_dedup_hash
from app.accounting.services.validation import (
    classify_integrity_error,
    derive_scoped_dedup_hash,
    validate_post_command,
)
from sqlalchemy.exc import IntegrityError

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
_TODAY = date(2026, 12, 27)


def _inst(*, allows_fractional: bool = False, quantity_scale: int = 0, is_active: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        currency="INR",
        allows_fractional=allows_fractional,
        quantity_scale=quantity_scale,
        is_active=is_active,
    )


def _base_cmd(**overrides) -> PostTransactionCommand:
    defaults = {
        "user_id": uuid4(),
        "portfolio_id": uuid4(),
        "account_id": uuid4(),
        "txn_type": "DEPOSIT",
        "trade_date": _TODAY,
        "effective_at": _NOW,
        "currency": "INR",
        "gross_amount": Decimal("1000"),
        "net_amount": Decimal("1000"),
        "source_type": "manual",
        "is_external_cash_flow": True,
        "idempotency_key": "dep-1",
        "legs": (
            JournalLegInput("CASH", "DEBIT", Decimal("1000"), "INR"),
            JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("1000"), "INR"),
        ),
    }
    defaults.update(overrides)
    return PostTransactionCommand(**defaults)


def test_derive_scoped_dedup_hash_scopes_by_user_portfolio_account() -> None:
    u1, u2, p1, a1 = uuid4(), uuid4(), uuid4(), uuid4()
    h1 = derive_scoped_dedup_hash(
        user_id=u1, portfolio_id=p1, account_id=a1, idempotency_key="k1", explicit_dedup_hash=None
    )
    h2 = derive_scoped_dedup_hash(
        user_id=u1, portfolio_id=p1, account_id=a1, idempotency_key="k1", explicit_dedup_hash=None
    )
    h_other_user = derive_scoped_dedup_hash(
        user_id=u2, portfolio_id=p1, account_id=a1, idempotency_key="k1", explicit_dedup_hash=None
    )
    assert h1 == h2
    assert len(h1) == 64
    assert h1 != h_other_user

    with pytest.raises(InvalidFinancialValueError):
        derive_scoped_dedup_hash(
            user_id=u1, portfolio_id=p1, account_id=a1, idempotency_key=None, explicit_dedup_hash="z" * 64
        )
    with pytest.raises(InvalidFinancialValueError):
        derive_scoped_dedup_hash(
            user_id=u1, portfolio_id=p1, account_id=a1, idempotency_key="   ", explicit_dedup_hash=None
        )

    # Explicit dedup_hash is also scoped by user + portfolio + account.
    a2 = uuid4()
    exp = "a" * 64
    e1 = derive_scoped_dedup_hash(
        user_id=u1, portfolio_id=p1, account_id=a1, idempotency_key=None, explicit_dedup_hash=exp
    )
    e2 = derive_scoped_dedup_hash(
        user_id=u1, portfolio_id=p1, account_id=a2, idempotency_key=None, explicit_dedup_hash=exp
    )
    assert e1 != e2
    assert e1 != exp


def test_validate_post_command_happy_path_and_fx_rounding() -> None:
    cmd = _base_cmd(
        currency="USD",
        fx_rate_to_base=Decimal("84.512345"),
        gross_amount=Decimal("10"),
        net_amount=Decimal("10"),
        settlement_status="CONFIRMED",
        settlement_date=_TODAY,
        legs=(
            JournalLegInput("CASH", "DEBIT", Decimal("10"), "USD", fx_rate_to_base=Decimal("84.512345")),
            JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("10"), "USD", fx_rate_to_base=Decimal("84.512345")),
        ),
    )
    res = validate_post_command(
        cmd, portfolio_base_currency="INR", instruments={}, dedup_hash="a" * 64
    )
    assert res.base_currency == "INR"
    assert res.legs[0].base_amount == Decimal("845.123450")


def test_validate_post_command_rejects_bad_txn_types_settlement_and_floats() -> None:
    with pytest.raises(InvalidFinancialValueError, match="REVERSAL"):
        validate_post_command(
            _base_cmd(txn_type="REVERSAL"),
            portfolio_base_currency="INR",
            instruments={},
            dedup_hash="a" * 64,
        )

    with pytest.raises(InvalidFinancialValueError, match="UNCONFIRMED"):
        validate_post_command(
            _base_cmd(settlement_status="UNCONFIRMED", settlement_date=_TODAY),
            portfolio_base_currency="INR",
            instruments={},
            dedup_hash="a" * 64,
        )

    with pytest.raises(InvalidFinancialValueError, match="settlement_date"):
        validate_post_command(
            _base_cmd(settlement_status="CONFIRMED", settlement_date=None),
            portfolio_base_currency="INR",
            instruments={},
            dedup_hash="a" * 64,
        )

    with pytest.raises(InvalidFinancialValueError, match="ADJUSTMENT"):
        validate_post_command(
            _base_cmd(txn_type="ADJUSTMENT", notes="  "),
            portfolio_base_currency="INR",
            instruments={},
            dedup_hash="a" * 64,
        )

    with pytest.raises(TypeError):
        validate_post_command(
            _base_cmd(gross_amount=10.5),
            portfolio_base_currency="INR",
            instruments={},
            dedup_hash="a" * 64,
        )


def test_validate_post_command_rejects_currency_and_balance_errors() -> None:
    with pytest.raises(CurrencyMismatchError):
        validate_post_command(
            _base_cmd(
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("100"), "INR", base_currency="USD"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("100"), "INR", base_currency="INR"),
                )
            ),
            portfolio_base_currency="INR",
            instruments={},
            dedup_hash="a" * 64,
        )

    with pytest.raises(UnbalancedJournalError, match="currency"):
        validate_post_command(
            _base_cmd(
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("100"), "INR"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("99"), "INR"),
                )
            ),
            portfolio_base_currency="INR",
            instruments={},
            dedup_hash="a" * 64,
        )

    with pytest.raises(UnbalancedJournalError, match="base_currency"):
        validate_post_command(
            _base_cmd(
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("10"), "USD", base_amount=Decimal("845")),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("10"), "USD", base_amount=Decimal("846")),
                )
            ),
            portfolio_base_currency="INR",
            instruments={},
            dedup_hash="a" * 64,
        )


def test_validate_post_command_instrument_quantity_and_fee_rules() -> None:
    eq = _inst(allows_fractional=False, quantity_scale=0)
    eth = _inst(allows_fractional=True, quantity_scale=12)
    instruments = {eq.id: eq, eth.id: eth}

    # Fractional quantity on whole-share equity rejected.
    with pytest.raises(InvalidFinancialValueError):
        validate_post_command(
            _base_cmd(
                txn_type="BUY",
                is_external_cash_flow=False,
                legs=(
                    JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("100"), "INR", instrument_id=eq.id, quantity=Decimal("1.5")),
                    JournalLegInput("CASH", "CREDIT", Decimal("100"), "INR"),
                ),
            ),
            portfolio_base_currency="INR",
            instruments=instruments,
            dedup_hash="a" * 64,
        )

    # Fee total mismatch rejected.
    with pytest.raises(FeeJournalMismatchError):
        validate_post_command(
            _base_cmd(
                txn_type="BUY",
                is_external_cash_flow=False,
                legs=(
                    JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("100"), "INR", instrument_id=eq.id, quantity=Decimal("1"), capitalized_fee_amount=Decimal("10"), capitalized_fee_base_amount=Decimal("10")),
                    JournalLegInput("CASH", "CREDIT", Decimal("100"), "INR"),
                ),
                fees=(
                    FeeInput("BROKERAGE", False, True, Decimal("5"), "INR", journal_entry_line_no=1),
                ),
            ),
            portfolio_base_currency="INR",
            instruments=instruments,
            dedup_hash="a" * 64,
        )

    # Crypto gas fee without matching CREDIT ASSET_POSITION disposal leg rejected.
    with pytest.raises(FeeJournalMismatchError, match="gas fee"):
        validate_post_command(
            _base_cmd(
                txn_type="FEES",
                is_external_cash_flow=False,
                legs=(
                    JournalLegInput("EXPENSE_FEE", "DEBIT", Decimal("500"), "INR"),
                    JournalLegInput("CASH", "CREDIT", Decimal("500"), "INR"),
                ),
                fees=(
                    FeeInput(
                        "NETWORK_GAS_FEE",
                        False,
                        False,
                        Decimal("500"),
                        "INR",
                        journal_entry_line_no=1,
                        fee_instrument_id=eth.id,
                        fee_instrument_qty=Decimal("0.002"),
                    ),
                ),
            ),
            portfolio_base_currency="INR",
            instruments=instruments,
            dedup_hash="a" * 64,
        )


def test_reversal_dedup_hash_is_deterministic_and_scoped() -> None:
    u1, p1, t1 = uuid4(), uuid4(), uuid4()
    assert _reversal_dedup_hash(
        user_id=u1, portfolio_id=p1, orig_txn_id=t1, idempotency_key="rev-1"
    ) == _reversal_dedup_hash(
        user_id=u1, portfolio_id=p1, orig_txn_id=t1, idempotency_key="rev-1"
    )
    assert _reversal_dedup_hash(
        user_id=u1, portfolio_id=p1, orig_txn_id=t1, idempotency_key="rev-1"
    ) != _reversal_dedup_hash(
        user_id=u1, portfolio_id=p1, orig_txn_id=t1, idempotency_key="rev-2"
    )


def test_validate_post_command_rejects_semantic_and_instrument_currency_mismatches() -> None:
    eq = _inst(allows_fractional=False, quantity_scale=0)
    instruments = {eq.id: eq}

    # Mathematically balanced DEPOSIT using ASSET_POSITION instead of EXTERNAL_CAPITAL -> rejected.
    with pytest.raises(InvalidFinancialValueError, match="prohibits"):
        validate_post_command(
            _base_cmd(
                txn_type="DEPOSIT",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("100"), "INR"),
                    JournalLegInput("ASSET_POSITION", "CREDIT", Decimal("100"), "INR", instrument_id=eq.id, quantity=Decimal("1")),
                ),
            ),
            portfolio_base_currency="INR",
            instruments=instruments,
            dedup_hash="a" * 64,
        )

    # Mathematically balanced BUY using EXTERNAL_CAPITAL -> rejected.
    with pytest.raises(InvalidFinancialValueError, match="prohibits"):
        validate_post_command(
            _base_cmd(
                txn_type="BUY",
                is_external_cash_flow=False,
                legs=(
                    JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("100"), "INR", instrument_id=eq.id, quantity=Decimal("1")),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("100"), "INR"),
                ),
            ),
            portfolio_base_currency="INR",
            instruments=instruments,
            dedup_hash="a" * 64,
        )

    # Instrument currency mismatch (USD leg for INR instrument) -> CurrencyMismatchError.
    with pytest.raises(CurrencyMismatchError, match="instrument currency"):
        validate_post_command(
            _base_cmd(
                txn_type="BUY",
                is_external_cash_flow=False,
                currency="USD",
                legs=(
                    JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("100"), "USD", instrument_id=eq.id, quantity=Decimal("1")),
                    JournalLegInput("CASH", "CREDIT", Decimal("100"), "USD"),
                ),
            ),
            portfolio_base_currency="INR",
            instruments=instruments,
            dedup_hash="a" * 64,
        )

    # Balanced BUY with REALIZED_GAIN_LOSS leg -> rejected by strict allowlist.
    with pytest.raises(InvalidFinancialValueError, match="prohibits journal legs"):
        validate_post_command(
            _base_cmd(
                txn_type="BUY",
                is_external_cash_flow=False,
                legs=(
                    JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("100"), "INR", instrument_id=eq.id, quantity=Decimal("1")),
                    JournalLegInput("CASH", "CREDIT", Decimal("80"), "INR"),
                    JournalLegInput("REALIZED_GAIN_LOSS", "CREDIT", Decimal("20"), "INR"),
                ),
            ),
            portfolio_base_currency="INR",
            instruments=instruments,
            dedup_hash="a" * 64,
        )

    # BUY with quantity = 0 -> rejected.
    with pytest.raises(InvalidFinancialValueError, match="quantity > 0"):
        validate_post_command(
            _base_cmd(
                txn_type="BUY",
                is_external_cash_flow=False,
                legs=(
                    JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("100"), "INR", instrument_id=eq.id, quantity=Decimal("0")),
                    JournalLegInput("CASH", "CREDIT", Decimal("100"), "INR"),
                ),
            ),
            portfolio_base_currency="INR",
            instruments=instruments,
            dedup_hash="a" * 64,
        )

    # MERGER missing CREDIT ASSET_POSITION -> rejected.
    with pytest.raises(InvalidFinancialValueError, match="MERGER"):
        validate_post_command(
            _base_cmd(
                txn_type="MERGER",
                is_external_cash_flow=False,
                legs=(
                    JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("100"), "INR", instrument_id=eq.id, quantity=Decimal("1")),
                    JournalLegInput("CORPORATE_ACTION_CLEARING", "CREDIT", Decimal("100"), "INR"),
                ),
            ),
            portfolio_base_currency="INR",
            instruments=instruments,
            dedup_hash="a" * 64,
        )

    # ADJUSTMENT with prohibited account (EXTERNAL_CAPITAL) -> rejected.
    with pytest.raises(InvalidFinancialValueError, match="prohibits journal legs"):
        validate_post_command(
            _base_cmd(
                txn_type="ADJUSTMENT",
                is_external_cash_flow=False,
                notes="Reconcile cash",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("10"), "INR"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("10"), "INR"),
                ),
            ),
            portfolio_base_currency="INR",
            instruments=instruments,
            dedup_hash="a" * 64,
        )

    # ADJUSTMENT missing ADJUSTMENT_SUSPENSE/COST_BASIS_CLEARING -> rejected.
    with pytest.raises(InvalidFinancialValueError, match="ADJUSTMENT requires"):
        validate_post_command(
            _base_cmd(
                txn_type="ADJUSTMENT",
                is_external_cash_flow=False,
                notes="Bad adjust",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("10"), "INR"),
                    JournalLegInput("CASH", "CREDIT", Decimal("10"), "INR"),
                ),
            ),
            portfolio_base_currency="INR",
            instruments=instruments,
            dedup_hash="a" * 64,
        )

    # Valid ADJUSTMENT (cash drift fix) -> accepted.
    adj = validate_post_command(
        _base_cmd(
            txn_type="ADJUSTMENT",
            is_external_cash_flow=False,
            notes="Rounding 0.01 fix",
            gross_amount=Decimal("0.01"),
            net_amount=Decimal("0.01"),
            legs=(
                JournalLegInput("CASH", "DEBIT", Decimal("0.01"), "INR"),
                JournalLegInput("ADJUSTMENT_SUSPENSE", "CREDIT", Decimal("0.01"), "INR"),
            ),
        ),
        portfolio_base_currency="INR",
        instruments=instruments,
        dedup_hash="a" * 64,
    )
    assert adj.txn_type.value == "ADJUSTMENT"

    # is_external_cash_flow=True rejected on BUY, DIVIDEND, ADJUSTMENT.
    for bad_txn, legs in (
        (
            "BUY",
            (
                JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("100"), "INR", instrument_id=eq.id, quantity=Decimal("1")),
                JournalLegInput("CASH", "CREDIT", Decimal("100"), "INR"),
            ),
        ),
        (
            "DIVIDEND",
            (
                JournalLegInput("CASH", "DEBIT", Decimal("100"), "INR"),
                JournalLegInput("INCOME_DIVIDEND", "CREDIT", Decimal("100"), "INR"),
            ),
        ),
        (
            "ADJUSTMENT",
            (
                JournalLegInput("CASH", "DEBIT", Decimal("100"), "INR"),
                JournalLegInput("ADJUSTMENT_SUSPENSE", "CREDIT", Decimal("100"), "INR"),
            ),
        ),
    ):
        with pytest.raises(InvalidFinancialValueError, match="is_external_cash_flow=False"):
            validate_post_command(
                _base_cmd(
                    txn_type=bad_txn,
                    is_external_cash_flow=True,
                    notes="note" if bad_txn == "ADJUSTMENT" else None,
                    legs=legs,
                ),
                portfolio_base_currency="INR",
                instruments=instruments,
                dedup_hash="a" * 64,
            )

    # TRANSFER_IN external vs intra-portfolio leg consistency.
    with pytest.raises(InvalidFinancialValueError, match="prohibits COST_BASIS_CLEARING"):
        validate_post_command(
            _base_cmd(
                txn_type="TRANSFER_IN",
                is_external_cash_flow=True,
                legs=(
                    JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("100"), "INR", instrument_id=eq.id, quantity=Decimal("1")),
                    JournalLegInput("COST_BASIS_CLEARING", "CREDIT", Decimal("100"), "INR"),
                ),
            ),
            portfolio_base_currency="INR",
            instruments=instruments,
            dedup_hash="a" * 64,
        )

    with pytest.raises(InvalidFinancialValueError, match="prohibits EXTERNAL_CAPITAL"):
        validate_post_command(
            _base_cmd(
                txn_type="TRANSFER_OUT",
                is_external_cash_flow=False,
                legs=(
                    JournalLegInput("EXTERNAL_CAPITAL", "DEBIT", Decimal("100"), "INR"),
                    JournalLegInput("ASSET_POSITION", "CREDIT", Decimal("100"), "INR", instrument_id=eq.id, quantity=Decimal("1")),
                ),
            ),
            portfolio_base_currency="INR",
            instruments=instruments,
            dedup_hash="a" * 64,
        )


def test_classify_integrity_error_distinguishes_unique_from_fk_and_check() -> None:
    for dup_constraint in (
        "uq_transactions_portfolio_dedup_hash",
        "uq_transactions_unique_reversal_target",
        "uq_transaction_fees_unique_fee_reversal_target",
    ):
        uniq_exc = IntegrityError("stmt", {}, SimpleNamespace(sqlstate="23505", constraint_name=dup_constraint))
        with pytest.raises(DuplicateTransactionError):
            classify_integrity_error(uniq_exc)

    for non_dup_unique in ("uq_transaction_entries_txn_line_no", "uq_transactions_portfolio_date_seq"):
        other_uniq = IntegrityError("stmt", {}, SimpleNamespace(sqlstate="23505", constraint_name=non_dup_unique))
        with pytest.raises(AccountingError) as other_info:
            classify_integrity_error(other_uniq)
        assert not isinstance(other_info.value, DuplicateTransactionError)

    fk_exc = IntegrityError("stmt", {}, SimpleNamespace(sqlstate="23503", constraint_name="fk_test"))
    with pytest.raises(AccountingError) as fk_info:
        classify_integrity_error(fk_exc)
    assert not isinstance(fk_info.value, DuplicateTransactionError)

    chk_exc = IntegrityError("stmt", {}, SimpleNamespace(sqlstate="23514", constraint_name="ck_test"))
    with pytest.raises(AccountingError) as chk_info:
        classify_integrity_error(chk_exc)
    assert not isinstance(chk_info.value, DuplicateTransactionError)
