"""Unit tests for Stage C1: DAG topology, METRIC_REGISTRY, prose scanner, & 194S classifier."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from app.ai_core.dag.capabilities import (
    Vda194SAssessmentArgs,
    classify_vda_transfer_194s,
    evaluate_vda_194s_aggregation,
)
from app.ai_core.dag.executor import _DagBudgetTracker
from app.ai_core.dag.graph import (
    DAG_EDGES,
    SPECIALIST_SPECS,
    TOPOLOGICAL_ORDER,
    validate_dag_topology,
)
from app.ai_core.dag.metrics import (
    NumericClaimInput,
    SpecialistModelOutput,
    ValidatedNumericClaim,
    scan_ungrounded_prose_numbers,
    validate_specialist_claims,
)
from app.db.models.ai_core import EvidenceLedgerEntry
from pydantic import ValidationError


def test_static_dag_topology_and_cycle_rejection() -> None:
    assert len(TOPOLOGICAL_ORDER) == 13
    assert TOPOLOGICAL_ORDER[-1] == "independent_reviewer"

    # Cycle must fail closed
    cyclic = dict(DAG_EDGES)
    cyclic["portfolio_holdings_analyst"] = (("indian_equity_specialist", True),)
    with pytest.raises(ValueError, match="Cycle"):
        validate_dag_topology(cyclic, SPECIALIST_SPECS)

    # Unknown upstream must fail closed
    bad_dep = dict(DAG_EDGES)
    bad_dep["portfolio_holdings_analyst"] = (("nonexistent_agent", True),)
    with pytest.raises(ValueError, match="Unknown"):
        validate_dag_topology(bad_dep, SPECIALIST_SPECS)


def test_numeric_claim_input_forbids_model_validation_status() -> None:
    with pytest.raises(ValidationError):
        NumericClaimInput(
            metric_id="portfolio.market_value_inr",
            claim_text="Value is 100",
            value=Decimal("100"),
            unit="INR",
            evidence_refs=["E1"],
            validation_status="verified_source",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        SpecialistModelOutput(
            summary="Summary",
            confidence=0.99,  # type: ignore[call-arg]
        )


def test_metric_registry_enforces_unit_period_and_source_type() -> None:
    uid = uuid.uuid4()
    run_id = uuid.uuid4()
    ev = EvidenceLedgerEntry(
        id=uuid.uuid4(),
        research_run_id=run_id,
        user_id=uid,
        evidence_code="E1",
        tool_name="dag_portfolio_breakdown",
        source_type="dag_capability",
        source_ref="portfolio:1",
        data_sha256="a" * 64,
        as_of_timestamp=datetime.now(timezone.utc),
        payload_json={"total_market_value_inr": "150000", "currency": "INR"},
    )

    # Wrong unit for portfolio.market_value_inr (PCT instead of INR) -> unverified
    bad_unit = NumericClaimInput(
        metric_id="portfolio.market_value_inr",
        claim_text="Market value is 15%",
        value=Decimal("15"),
        unit="PCT",
        evidence_refs=["E1"],
        field_path="total_market_value_inr",
    )
    # Unknown metric_id -> unverified
    unknown_metric = NumericClaimInput(
        metric_id="portfolio.fabricated_metric",
        claim_text="Fabricated 100",
        value=Decimal("100"),
        unit="INR",
        evidence_refs=["E1"],
    )
    # Missing required evaluation_period for portfolio.max_drawdown_pct -> unverified
    missing_period = NumericClaimInput(
        metric_id="portfolio.max_drawdown_pct",
        claim_text="Drawdown -12.5%",
        value=Decimal("-12.5"),
        unit="PCT",
        evidence_refs=["E1"],
    )
    # Valid claim
    valid_mv = NumericClaimInput(
        metric_id="portfolio.market_value_inr",
        claim_text="Market value is INR 150000",
        value=Decimal("150000"),
        unit="INR",
        evidence_refs=["E1"],
        field_path="total_market_value_inr",
    )

    validated, unverified_cnt = validate_specialist_claims(
        [bad_unit, unknown_metric, missing_period, valid_mv],
        evidence_entries=[ev],
        research_run_id=run_id,
        user_id=uid,
    )
    assert unverified_cnt == 3
    assert validated[0].validation_status == "unverified"
    assert validated[1].validation_status == "unverified"
    assert validated[2].validation_status == "unverified"
    assert validated[3].validation_status == "verified_source"


def test_contextual_prose_scanner_adversarial_cases() -> None:
    ev = EvidenceLedgerEntry(
        id=uuid.uuid4(),
        research_run_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        evidence_code="E1",
        tool_name="dag_portfolio_breakdown",
        source_type="dag_capability",
        source_ref="portfolio:1",
        data_sha256="a" * 64,
        as_of_timestamp=datetime.now(timezone.utc),
        payload_json={"weight_pct": "15", "total_market_value_inr": "150000"},
    )
    verified_conc = ValidatedNumericClaim(
        metric_id="portfolio.equity_concentration_pct",
        claim_text="Single-stock equity concentration is 15%",
        value=Decimal("15"),
        unit="PCT",
        evidence_refs=["E1"],
        validation_status="verified_source",
        validation_reason="Verified",
    )
    verified_mv = ValidatedNumericClaim(
        metric_id="portfolio.market_value_inr",
        claim_text="Total portfolio market value is INR 150000",
        value=Decimal("150000"),
        unit="INR",
        evidence_refs=["E1"],
        validation_status="verified_source",
        validation_reason="Verified",
    )

    # 1) Grounded prose with lakh/bps/allowlisted Section 194S/ISO date/E1 passes
    bad, reasons = scan_ungrounded_prose_numbers(
        texts=[
            "As of 2026-03-31 under Section 194S (FY 2025-26), total portfolio value is 1.50 lakh INR (E1).",
            "Single-stock concentration is 1500 bps.",
        ],
        validated_claims=[verified_conc, verified_mv],
        evidence_entries=[ev],
        known_isins=frozenset({"INE002A01018"}),
    )
    assert not bad, reasons

    # 2) Fabricated statutory reference Section 999999 must fail closed
    bad2, _ = scan_ungrounded_prose_numbers(
        texts=["Per Section 999999 rules apply."],
        validated_claims=[verified_conc],
        evidence_entries=[ev],
    )
    assert bad2

    # 3) Verified 15% concentration cannot validate an unrelated 15% return prose claim
    bad3, _ = scan_ungrounded_prose_numbers(
        texts=["Annualized return was 15% over the year."],
        validated_claims=[verified_conc],
        evidence_entries=[ev],
    )
    assert bad3

    # 4) Ungrounded financial figure smuggled into limitations must fail closed
    bad4, _ = scan_ungrounded_prose_numbers(
        texts=["Limitation: hidden debt of ₹50,000 was excluded."],
        validated_claims=[verified_conc],
        evidence_entries=[ev],
    )
    assert bad4


def test_section_194s_server_derived_tri_state_classifier() -> None:
    # 1) Verified self-custody transfer excluded
    s1, _ = classify_vda_transfer_194s(
        {
            "verified_evidence": {
                "legal_evidence_verified": True,
                "evidence_document_ref": "doc:wallet_attest_1",
                "txn_type": "self_custody_transfer",
                "beneficial_ownership_changed": False,
            },
            "legal_transfer_for_consideration": True,  # untrusted flag cannot override!
        }
    )
    assert s1 == "non_qualifying_transfer"

    # 1b) Unverified self-custody claim without verified_evidence -> indeterminate (C-41)
    s1_unverified, _ = classify_vda_transfer_194s(
        {
            "txn_type": "self_custody_transfer",
            "beneficial_ownership_changed": False,
        }
    )
    assert s1_unverified == "indeterminate"

    # 2) Exchange withdrawal without beneficial ownership proof -> indeterminate
    s2, _ = classify_vda_transfer_194s(
        {
            "verified_evidence": {
                "legal_evidence_verified": True,
                "evidence_document_ref": "doc:exch_1",
                "txn_type": "exchange_withdrawal",
                "beneficial_ownership_changed": None,
            },
            "legal_transfer_for_consideration": True,
        }
    )
    assert s2 == "indeterminate"

    # 3) Documented sale for consideration with verified legal evidence qualifies
    s3, _ = classify_vda_transfer_194s(
        {
            "source_type": "broker_sync",
            "supporting_evidence_ref": "ir-123",
            "ledger_gross_inr": "25000",
            "verified_evidence": {
                "legal_evidence_verified": True,
                "evidence_document_ref": "doc:contract_123",
                "txn_type": "vda_sale",
                "beneficial_ownership_changed": True,
                "transferor": "Alice",
                "transferee": "Bob",
                "legal_payer": "Bob",
                "legal_payee": "Alice",
                "payer_classification": "other",
                "payee_residency": "resident",
                "consideration_paid_or_payable_inr": "25000",
            },
        }
    )
    assert s3 == "qualifying_transfer_for_consideration"

    # 3b) Normalized import WITHOUT legal_evidence_verified=True -> indeterminate (C-44)
    s3_norm_only, _ = classify_vda_transfer_194s(
        {
            "source_type": "broker_sync",
            "ledger_gross_inr": "25000",
            "verified_evidence": {
                "txn_type": "vda_sale",
                "beneficial_ownership_changed": True,
                "transferor": "Alice",
                "transferee": "Bob",
                "legal_payer": "Bob",
                "legal_payee": "Alice",
                "payer_classification": "other",
                "payee_residency": "resident",
                "consideration_paid_or_payable_inr": "25000",
            },
        }
    )
    assert s3_norm_only == "indeterminate"

    # 4) Aggregation separates applicability from deduction/deposit
    agg = evaluate_vda_194s_aggregation(
        financial_year="FY 2025-26",
        records=[
            {
                "transaction_id": "tx-1",
                "trade_date": "2025-07-15",
                "source_type": "broker_sync",
                "supporting_evidence_ref": "ir-123",
                "ledger_gross_inr": "25000",
                "verified_evidence": {
                    "legal_evidence_verified": True,
                    "evidence_document_ref": "doc:contract_123",
                    "txn_type": "vda_sale",
                    "beneficial_ownership_changed": True,
                    "transferor": "Alice",
                    "transferee": "Bob",
                    "legal_payer": "Bob",
                    "legal_payee": "Alice",
                    "payer_classification": "other",
                    "payee_residency": "resident",
                    "consideration_paid_or_payable_inr": "25000",
                },
                "tds_deducted_inr": "0",
                "tds_deposited_confirmed": False,
            }
        ],
    )
    assert agg["tds_applicable"] is True
    assert agg["tds_deducted_inr"] == "0"
    assert agg["tds_deposited_confirmed"] is False
    assert agg["classifications"][0]["classification"] == "qualifying_transfer_for_consideration"

    # 5) Missing legal-party/consideration evidence -> tds_applicable=None + limitation
    agg_ind = evaluate_vda_194s_aggregation(
        financial_year="FY 2025-26",
        records=[
            {
                "transaction_id": "tx-2",
                "trade_date": "2025-07-15",
                "source_type": "manual",
                "txn_type": "exchange_withdrawal",
            }
        ],
    )
    assert agg_ind["tds_applicable"] is None
    assert agg_ind["limitations"]

    # 6) Model cannot pass arbitrary records into Vda194SAssessmentArgs
    with pytest.raises(ValidationError):
        Vda194SAssessmentArgs(financial_year="FY 2025-26", records=[{"txn_type": "vda_sale"}])  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_dag_budget_tracker_non_transferable_reservations() -> None:
    tracker = _DagBudgetTracker()
    # Non-reserved model calls cap at 10 (14 - 4 reserved)
    for _ in range(10):
        assert await tracker.try_reserve_model_call(is_reserved_slot=False) is True
    assert await tracker.try_reserve_model_call(is_reserved_slot=False) is False
    # Reserved synthesis/reviewer calls still succeed up to 14
    for _ in range(4):
        assert await tracker.try_reserve_model_call(is_reserved_slot=True) is True
    assert await tracker.try_reserve_model_call(is_reserved_slot=True) is False
