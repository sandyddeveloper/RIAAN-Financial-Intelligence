"""Offline unit tests for Phase 3 strict Pydantic schemas, OpenAPI routes, and Decimal serialization."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from app.accounting.schemas import (
    CreateAccountRequest,
    CreatePortfolioRequest,
    PostTransactionRequest,
    ReverseTransactionRequest,
    UpdatePortfolioRequest,
)
from app.accounting.services.query_service import _fmt_recon_value
from app.main import create_app
from pydantic import ValidationError
from tests.conftest import make_test_settings

pytestmark = pytest.mark.unit


def test_strict_request_schemas_reject_extra_fields_and_floats() -> None:
    with pytest.raises(ValidationError):
        CreatePortfolioRequest(name="Core", unexpected_field="x")  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        UpdatePortfolioRequest(name="Core", base_currency="USD")  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        CreateAccountRequest(
            account_type="demat_equity",
            institution_name="Groww",
            label="Main",
            user_id=str(uuid4()),  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        ReverseTransactionRequest(notes="undo", extra_flag=True)  # type: ignore[call-arg]

    # Float amount rejected by StrictDecimal.
    with pytest.raises(ValidationError):
        PostTransactionRequest(
            account_id=uuid4(),
            txn_type="DEPOSIT",
            trade_date=date(2026, 12, 29),
            effective_at=datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc),
            currency="INR",
            gross_amount=100.5,  # type: ignore[arg-type]
            net_amount="100.5",
            is_external_cash_flow=True,
            idempotency_key="k1",
            legs=[
                {"entry_account_type": "CASH", "direction": "DEBIT", "amount": "100.5", "currency": "INR"},
                {"entry_account_type": "EXTERNAL_CAPITAL", "direction": "CREDIT", "amount": "100.5", "currency": "INR"},
            ],
        )

    # Extra field on nested leg rejected.
    with pytest.raises(ValidationError):
        PostTransactionRequest(
            account_id=uuid4(),
            txn_type="DEPOSIT",
            trade_date=date(2026, 12, 29),
            effective_at=datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc),
            currency="INR",
            gross_amount="100",
            net_amount="100",
            is_external_cash_flow=True,
            idempotency_key="k1",
            legs=[
                {
                    "entry_account_type": "CASH",
                    "direction": "DEBIT",
                    "amount": "100",
                    "currency": "INR",
                    "rogue": 1,
                },
                {"entry_account_type": "EXTERNAL_CAPITAL", "direction": "CREDIT", "amount": "100", "currency": "INR"},
            ],
        )

    valid = PostTransactionRequest(
        account_id=uuid4(),
        txn_type="DEPOSIT",
        trade_date=date(2026, 12, 29),
        effective_at=datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc),
        currency="INR",
        gross_amount="100.25",
        net_amount="100.25",
        is_external_cash_flow=True,
        idempotency_key="k1",
        legs=[
            {"entry_account_type": "CASH", "direction": "DEBIT", "amount": "100.25", "currency": "INR"},
            {"entry_account_type": "EXTERNAL_CAPITAL", "direction": "CREDIT", "amount": "100.25", "currency": "INR"},
        ],
    )
    assert valid.gross_amount == Decimal("100.25")


def test_accounting_openapi_routes_registered_and_read_only_safe() -> None:
    app = create_app(make_test_settings())
    paths = app.openapi()["paths"]
    expected = {
        "/api/v1/portfolios",
        "/api/v1/portfolios/{portfolio_id}",
        "/api/v1/portfolios/{portfolio_id}/accounts",
        "/api/v1/portfolios/{portfolio_id}/accounts/{account_id}",
        "/api/v1/instruments",
        "/api/v1/instruments/{instrument_id}",
        "/api/v1/portfolios/{portfolio_id}/transactions/preview",
        "/api/v1/portfolios/{portfolio_id}/transactions",
        "/api/v1/portfolios/{portfolio_id}/transactions/{transaction_id}",
        "/api/v1/portfolios/{portfolio_id}/transactions/{transaction_id}/reverse",
        "/api/v1/portfolios/{portfolio_id}/positions",
        "/api/v1/portfolios/{portfolio_id}/positions/history",
        "/api/v1/portfolios/{portfolio_id}/cash-balances",
        "/api/v1/portfolios/{portfolio_id}/valuations",
        "/api/v1/portfolios/{portfolio_id}/valuations/latest",
        "/api/v1/portfolios/{portfolio_id}/reconciliation",
        "/api/v1/portfolios/{portfolio_id}/imports",
    }
    assert expected.issubset(set(paths.keys()))


def test_reconciliation_value_formatting_matches_scope() -> None:
    assert _fmt_recon_value("HOLDING_QTY", Decimal("10.5")) == "10.500000000000"
    assert _fmt_recon_value("COST_BASIS", Decimal("5000.25")) == "5000.250000"
    assert _fmt_recon_value("CASH_BALANCE", Decimal("0.01")) == "0.010000"
