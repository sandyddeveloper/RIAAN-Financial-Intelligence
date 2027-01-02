"""Unit tests enforcing strict recommendation-only policy and Task 2 schema boundary."""

from __future__ import annotations

import pytest
from app.core.exceptions import ForbiddenFinancialOperationError
from app.core.security import (
    FORBIDDEN_OPERATION_TOKENS,
    assert_capabilities_read_only,
    assert_read_only_operation,
)
from app.db.base import Base
from app.db.models import (  # noqa: F401
    AuditEvent,
    AuthSession,
    BrokerConnection,
    DataProvider,
    SystemConfig,
    User,
    UserSettings,
)
from app.main import create_app
from tests.conftest import make_test_settings

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "forbidden",
    [
        "place_order",
        "cancel_order",
        "modify_order",
        "buy_order",
        "sell_order",
        "purchase_mf",
        "redeem_mf",
        "create_sip",
        "cancel_sip",
        "withdraw_funds",
        "transfer_funds",
        "modify_broker_account",
    ],
)
def test_read_only_guard_blocks_forbidden_operations(forbidden: str) -> None:
    with pytest.raises(ForbiddenFinancialOperationError):
        assert_read_only_operation(forbidden)


def test_capability_allowlist_permits_read_and_blocks_write() -> None:
    assert_capabilities_read_only(["holdings.read", "quotes.read", "nav.read"])
    with pytest.raises(ForbiddenFinancialOperationError):
        assert_capabilities_read_only(["holdings.read", "orders.place"])
    with pytest.raises(ForbiddenFinancialOperationError):
        assert_capabilities_read_only(["unknown.capability"])


def test_openapi_schema_exposes_zero_forbidden_endpoints() -> None:
    app = create_app(make_test_settings())
    schema = app.openapi()
    paths = schema.get("paths", {})
    assert len(paths) > 0
    for path, methods in paths.items():
        lower_path = path.lower().replace("-", "_")
        for token in FORBIDDEN_OPERATION_TOKENS:
            assert token not in lower_path, f"Forbidden token '{token}' found in route '{path}'"
        for method, op in methods.items():
            op_id = str(op.get("operationId", "")).lower()
            for token in FORBIDDEN_OPERATION_TOKENS:
                assert token not in op_id, f"Forbidden token '{token}' in {method} {path} ({op_id})"


def test_schema_contains_approved_foundation_and_core_accounting_tables() -> None:
    expected_foundation = {
        "users",
        "user_settings",
        "auth_sessions",
        "broker_connections",
        "data_providers",
        "audit_events",
        "system_config",
    }
    expected_core_accounting = {
        "portfolios",
        "accounts",
        "asset_categories",
        "financial_instruments",
        "instrument_identifiers",
        "transactions",
        "transaction_entries",
        "transaction_fees",
        "corporate_actions",
        "corporate_action_applications",
        "dividend_records",
        "cash_balances",
        "position_snapshots",
        "price_history",
        "currency_exchange_rates",
        "portfolio_valuations",
        "external_imports",
        "import_records",
        "reconciliation_records",
    }
    expected_tax_lot_tables = {
        "tax_lot_rebuild_runs",
        "tax_lots",
        "tax_lot_disposals",
        "tax_lot_evidence",
    }
    expected_market_data_provider_tables = {
        "market_data_provider_credentials",
        "market_data_probe_reservations",
        "market_data_sync_runs",
        "provider_instrument_mappings",
        "market_data_parquet_catalog",
    }
    expected_ai_core_tables = {
        "llm_provider_configs",
        "research_runs",
        "evidence_ledger",
        "research_memory",
        "specialist_node_runs",
        "reviewer_verdicts",
    }
    actual = set(Base.metadata.tables.keys())
    assert (
        actual
        == expected_foundation
        | expected_core_accounting
        | expected_tax_lot_tables
        | expected_market_data_provider_tables
        | expected_ai_core_tables
    )
    # Forbidden trading/order tables MUST NOT exist.
    disallowed = {
        "orders",
        "broker_orders",
        "trade_executions",
        "sip_mandates",
        "fund_transfers",
        "withdrawals",
    }
    assert actual.isdisjoint(disallowed)


def test_cookie_auth_schemas_never_expose_refresh_token() -> None:
    app = create_app(make_test_settings())
    schema = app.openapi()
    cookie_schema = schema["components"]["schemas"]["CookieAuthTokenOutput"]
    assert "refresh_token" not in cookie_schema.get("properties", {})
    native_schema = schema["components"]["schemas"]["NativeAuthTokenOutput"]
    assert "refresh_token" in native_schema.get("properties", {})
    assert "token_storage_requirement" in native_schema.get("properties", {})
