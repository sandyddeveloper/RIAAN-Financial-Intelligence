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


def test_schema_contains_only_task_2_foundation_tables() -> None:
    expected = {
        "users",
        "user_settings",
        "auth_sessions",
        "broker_connections",
        "data_providers",
        "audit_events",
        "system_config",
    }
    actual = set(Base.metadata.tables.keys())
    assert actual == expected
    # Explicitly assert no Task 3 portfolio accounting tables exist yet.
    task3_forbidden = {"transactions", "holdings", "tax_lots", "portfolio_snapshots", "cas_imports"}
    assert actual.isdisjoint(task3_forbidden)


def test_cookie_auth_schemas_never_expose_refresh_token() -> None:
    app = create_app(make_test_settings())
    schema = app.openapi()
    cookie_schema = schema["components"]["schemas"]["CookieAuthTokenOutput"]
    assert "refresh_token" not in cookie_schema.get("properties", {})
    native_schema = schema["components"]["schemas"]["NativeAuthTokenOutput"]
    assert "refresh_token" in native_schema.get("properties", {})
    assert "token_storage_requirement" in native_schema.get("properties", {})
