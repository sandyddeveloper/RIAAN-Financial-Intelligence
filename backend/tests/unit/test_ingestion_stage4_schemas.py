"""Unit tests for Stage 4 Ingestion & Reconciliation API schemas and OpenAPI routes."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from app.accounting.schemas.ingestion import (
    CommitImportRequest,
    ResolveReconciliationRequest,
    RunReconciliationRequest,
)
from app.main import create_app
from pydantic import ValidationError
from tests.conftest import make_test_settings

pytestmark = pytest.mark.unit


def test_stage4_request_schemas_reject_extra_fields_and_floats() -> None:
    with pytest.raises(ValidationError):
        CommitImportRequest.model_validate({"decisions": [], "unexpected": True})

    with pytest.raises(ValidationError):
        RunReconciliationRequest.model_validate(
            {
                "items": [
                    {
                        "reconciliation_scope": "CASH_BALANCE",
                        "source_side": "broker_statement",
                        "statement_date": "2026-12-31",
                        "external_value": 100.5,  # binary float must be rejected
                        "unit_or_currency": "INR",
                    }
                ]
            }
        )

    valid_run = RunReconciliationRequest.model_validate(
        {
            "items": [
                {
                    "reconciliation_scope": "CASH_BALANCE",
                    "source_side": "broker_statement",
                    "statement_date": date(2026, 12, 31),
                    "external_value": "100.50",
                    "unit_or_currency": "INR",
                }
            ]
        }
    )
    assert valid_run.items[0].external_value == Decimal("100.50")

    with pytest.raises(ValidationError):
        ResolveReconciliationRequest.model_validate(
            {
                "resolution_status": "RESOLVED_BY_ADJUSTMENT",
                "resolution_notes": "Adjust cash",
                "adjustment_amount": True,  # bool must be rejected
            }
        )

    with pytest.raises(ValidationError):
        CommitImportRequest.model_validate(
            {
                "decisions": [
                    {
                        "import_record_id": str(uuid4()),
                        "action": "skip",
                        "reason": "ok",  # min_length=3
                    }
                ]
            }
        )


def test_stage4_openapi_routes_registered() -> None:
    app = create_app(settings=make_test_settings())
    paths = set(app.openapi()["paths"].keys())
    expected = {
        "/api/v1/portfolios/{portfolio_id}/imports",
        "/api/v1/portfolios/{portfolio_id}/imports/{import_id}",
        "/api/v1/portfolios/{portfolio_id}/imports/{import_id}/records",
        "/api/v1/portfolios/{portfolio_id}/imports/{import_id}/parse",
        "/api/v1/portfolios/{portfolio_id}/imports/{import_id}/commit",
        "/api/v1/portfolios/{portfolio_id}/reconciliation/run",
        "/api/v1/portfolios/{portfolio_id}/reconciliation/records",
        "/api/v1/portfolios/{portfolio_id}/reconciliation/records/{record_id}/resolve",
    }
    assert expected.issubset(paths)
