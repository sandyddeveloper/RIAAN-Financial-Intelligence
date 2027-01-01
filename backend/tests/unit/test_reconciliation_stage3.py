"""Unit tests for Stage 3 reconciliation run keys, tolerances, and status classification."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from app.accounting.errors import InvalidFinancialValueError
from app.accounting.services.reconciliation_service import (
    classify_reconciliation_status,
    compute_reconciliation_run_key,
    select_tolerance,
)

pytestmark = pytest.mark.unit


def test_reconciliation_run_key_deterministic_and_sensitive() -> None:
    uid, pid, aid, iid, imp_id = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    k1 = compute_reconciliation_run_key(
        user_id=uid,
        portfolio_id=pid,
        account_id=aid,
        source_side="broker_statement",
        import_id=imp_id,
        statement_date=date(2026, 12, 31),
        as_of_date=date(2026, 12, 31),
        reconciliation_scope="HOLDING_QTY",
        instrument_id=iid,
        external_position_key="FOLIO-123",
        unit_or_currency="INR",
        tolerance_policy_version="v1",
    )
    k2 = compute_reconciliation_run_key(
        user_id=uid,
        portfolio_id=pid,
        account_id=aid,
        source_side="broker_statement",
        import_id=imp_id,
        statement_date=date(2026, 12, 31),
        as_of_date=date(2026, 12, 31),
        reconciliation_scope="HOLDING_QTY",
        instrument_id=iid,
        external_position_key="FOLIO-123",
        unit_or_currency="INR",
        tolerance_policy_version="v1",
    )
    k3 = compute_reconciliation_run_key(
        user_id=uid,
        portfolio_id=pid,
        account_id=aid,
        source_side="cas_cams",
        import_id=imp_id,
        statement_date=date(2026, 12, 31),
        as_of_date=date(2026, 12, 31),
        reconciliation_scope="HOLDING_QTY",
        instrument_id=iid,
        external_position_key="FOLIO-123",
        unit_or_currency="INR",
        tolerance_policy_version="v1",
    )
    assert len(k1) == 64
    assert k1 == k2
    assert k1 != k3


def test_source_asset_and_scope_tolerances_and_classification() -> None:
    eq_tol = select_tolerance(
        source_side="broker_statement",
        reconciliation_scope="HOLDING_QTY",
        asset_group="equity",
        unit_or_currency="INR",
        external_value=Decimal("10"),
    )
    assert eq_tol == Decimal("0")

    mf_tol_cas = select_tolerance(
        source_side="cas_cams",
        reconciliation_scope="HOLDING_QTY",
        asset_group="mutual_fund",
        unit_or_currency="INR",
        external_value=Decimal("100.000"),
    )
    assert mf_tol_cas == Decimal("0.001000000000")

    mf_tol_broker = select_tolerance(
        source_side="broker_statement",
        reconciliation_scope="HOLDING_QTY",
        asset_group="mutual_fund",
        unit_or_currency="INR",
        external_value=Decimal("100.000"),
    )
    assert mf_tol_broker == Decimal("0.001000000000")

    manual_tol = select_tolerance(
        source_side="manual_check",
        reconciliation_scope="CASH_BALANCE",
        asset_group="cash",
        unit_or_currency="INR",
        external_value=Decimal("5000"),
    )
    assert manual_tol == Decimal("0")

    crypto_tol = select_tolerance(
        source_side="broker_statement",
        reconciliation_scope="HOLDING_QTY",
        asset_group="crypto",
        unit_or_currency="USD",
        external_value=Decimal("1.5"),
    )
    assert crypto_tol == Decimal("0.000000010000")

    cash_tol = select_tolerance(
        source_side="broker_statement",
        reconciliation_scope="CASH_BALANCE",
        asset_group="cash",
        unit_or_currency="INR",
        external_value=Decimal("5000"),
    )
    assert cash_tol == Decimal("0.010000000000")

    cb_tol_inr = select_tolerance(
        source_side="cas_cams",
        reconciliation_scope="COST_BASIS",
        asset_group="equity",
        unit_or_currency="INR",
        external_value=Decimal("500"),
    )
    assert cb_tol_inr == Decimal("1.000000000000")

    cb_tol_cas_large = select_tolerance(
        source_side="cas_cams",
        reconciliation_scope="COST_BASIS",
        asset_group="equity",
        unit_or_currency="INR",
        external_value=Decimal("50000"),
    )
    assert cb_tol_cas_large == Decimal("50.000000000000")

    cb_tol_broker_large = select_tolerance(
        source_side="broker_statement",
        reconciliation_scope="COST_BASIS",
        asset_group="equity",
        unit_or_currency="INR",
        external_value=Decimal("50000"),
    )
    assert cb_tol_broker_large == Decimal("50.000000000000")

    assert classify_reconciliation_status(
        reconciliation_scope="HOLDING_QTY",
        ledger_value=Decimal("10"),
        external_value=Decimal("10"),
        tolerance=eq_tol,
    ) == (Decimal("0.000000000000"), "MATCHED")

    assert classify_reconciliation_status(
        reconciliation_scope="CASH_BALANCE",
        ledger_value=Decimal("5000.00"),
        external_value=Decimal("5000.01"),
        tolerance=cash_tol,
    ) == (Decimal("0.010000000000"), "WITHIN_TOLERANCE")

    assert classify_reconciliation_status(
        reconciliation_scope="HOLDING_QTY",
        ledger_value=Decimal("10"),
        external_value=Decimal("11"),
        tolerance=eq_tol,
    ) == (Decimal("1.000000000000"), "DISCREPANCY_OPEN")

    with pytest.raises(InvalidFinancialValueError):
        select_tolerance(
            source_side="broker_statement",
            reconciliation_scope="HOLDING_QTY",
            asset_group="equity",
            unit_or_currency="INR",
            external_value=Decimal("1"),
            tolerance_policy_version="v99",
        )
