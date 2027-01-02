"""Server-controlled METRIC_REGISTRY, strict SpecialistArtifact schemas, & prose scanner (Stage C1)."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.ai_core.errors import LlmResponseValidationError
from app.ai_core.evidence import (
    ClaimUnit,
    DerivationSpec,
    DerivedOperand,
    NumericClaim,
    validate_citations,
)
from app.core.logging import redact_data
from app.db.models.ai_core import EvidenceLedgerEntry

MetricScope = Literal["portfolio", "instrument", "tax_lot", "currency", "vda_transfer"]

ALLOWED_STATUTORY_REFS = frozenset(
    {
        "Section 111A",
        "Section 112A",
        "Section 112",
        "Section 194S",
        "Section 115BBH",
        "FY 2024-25",
        "FY 2025-26",
        "FY 2026-27",
    }
)

REGISTERED_VERSION_TOKENS = frozenset({"in_2025_v1", "in_194s_classifier_v1", "v1", "0015"})

_ISO_DATE_TIME_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
)
_ISIN_RE = re.compile(r"\bIN[A-Z0-9]{10}\b")
_EVIDENCE_REF_RE = re.compile(r"\bE[1-9]\d*\b")
_STATUTORY_REF_RE = re.compile(
    r"\b(?:(?:Section|Sec\.|u/s)\s+\d+[A-Z]*|FY\s+\d{4}-\d{2})\b",
    re.IGNORECASE,
)

# Matches currency/signed/grouped/scale/unit numeric expressions including ranges.
_RANGE_OR_NUM_RE = re.compile(
    r"(?P<neg_paren>\(\s*)?"
    r"(?P<prefix>₹|INR\s*|USD\s*|\$\s*)?"
    r"(?P<sign>[+-])?"
    r"(?P<num>\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:\s*(?P<scale>lakhs?|crores?))?"
    r"(?:\s*(?P<unit>%|bps|INR|USD|units?))?"
    r"(?:\s*\))?",
    re.IGNORECASE,
)

_RANGE_EXPR_RE = re.compile(
    r"(?P<a>(?:₹|INR\s*|USD\s*|\$\s*)?[+-]?\d[\d,]*(?:\.\d+)?(?:\s*(?:lakhs?|crores?|%|bps|INR|USD))?)"
    r"\s*(?:–|-|to)\s*"
    r"(?P<b>(?:₹|INR\s*|USD\s*|\$\s*)?[+-]?\d[\d,]*(?:\.\d+)?(?:\s*(?:lakhs?|crores?|%|bps|INR|USD))?)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MetricSpec:
    metric_id: str
    canonical_unit: ClaimUnit
    permitted_dimensions: frozenset[ClaimUnit]
    scope: MetricScope
    evaluation_period_required: bool
    permitted_source_types: frozenset[str]
    permitted_derivations: frozenset[str]
    context_keywords: tuple[str, ...]


METRIC_REGISTRY: dict[str, MetricSpec] = {
    "portfolio.market_value_inr": MetricSpec(
        metric_id="portfolio.market_value_inr",
        canonical_unit="INR",
        permitted_dimensions=frozenset({"INR"}),
        scope="portfolio",
        evaluation_period_required=False,
        permitted_source_types=frozenset({"valuation", "positions", "dag_capability"}),
        permitted_derivations=frozenset({"add", "subtract"}),
        context_keywords=("market value", "portfolio value", "total value", "nav", "aum"),
    ),
    "portfolio.holdings_count": MetricSpec(
        metric_id="portfolio.holdings_count",
        canonical_unit="COUNT",
        permitted_dimensions=frozenset({"COUNT"}),
        scope="portfolio",
        evaluation_period_required=False,
        permitted_source_types=frozenset({"positions", "dag_capability"}),
        permitted_derivations=frozenset({"add", "subtract"}),
        context_keywords=("holdings", "positions", "count", "instruments"),
    ),
    "portfolio.equity_concentration_pct": MetricSpec(
        metric_id="portfolio.equity_concentration_pct",
        canonical_unit="PCT",
        permitted_dimensions=frozenset({"PCT"}),
        scope="instrument",
        evaluation_period_required=False,
        permitted_source_types=frozenset({"positions", "dag_capability"}),
        permitted_derivations=frozenset({"pct_change"}),
        context_keywords=("concentration", "equity weight", "single-stock", "allocation", "weight"),
    ),
    "portfolio.cash_ratio_pct": MetricSpec(
        metric_id="portfolio.cash_ratio_pct",
        canonical_unit="PCT",
        permitted_dimensions=frozenset({"PCT"}),
        scope="portfolio",
        evaluation_period_required=False,
        permitted_source_types=frozenset({"positions", "valuation", "dag_capability"}),
        permitted_derivations=frozenset({"pct_change"}),
        context_keywords=("cash", "liquidity", "cash ratio"),
    ),
    "portfolio.time_weighted_return_pct": MetricSpec(
        metric_id="portfolio.time_weighted_return_pct",
        canonical_unit="PCT",
        permitted_dimensions=frozenset({"PCT"}),
        scope="portfolio",
        evaluation_period_required=True,
        permitted_source_types=frozenset({"valuation", "market_data", "dag_capability"}),
        permitted_derivations=frozenset({"pct_change"}),
        context_keywords=("return", "twr", "cagr", "performance"),
    ),
    "portfolio.max_drawdown_pct": MetricSpec(
        metric_id="portfolio.max_drawdown_pct",
        canonical_unit="PCT",
        permitted_dimensions=frozenset({"PCT"}),
        scope="instrument",
        evaluation_period_required=True,
        permitted_source_types=frozenset({"market_data", "dag_capability"}),
        permitted_derivations=frozenset({"pct_change"}),
        context_keywords=("drawdown", "decline", "drop"),
    ),
    "portfolio.hhi_concentration": MetricSpec(
        metric_id="portfolio.hhi_concentration",
        canonical_unit="RATIO",
        permitted_dimensions=frozenset({"RATIO"}),
        scope="portfolio",
        evaluation_period_required=False,
        permitted_source_types=frozenset({"dag_capability"}),
        permitted_derivations=frozenset(),
        context_keywords=("hhi", "herfindahl"),
    ),
    "tax.unrealized_gain_inr": MetricSpec(
        metric_id="tax.unrealized_gain_inr",
        canonical_unit="INR",
        permitted_dimensions=frozenset({"INR"}),
        scope="tax_lot",
        evaluation_period_required=False,
        permitted_source_types=frozenset({"tax_lots", "dag_capability"}),
        permitted_derivations=frozenset({"add", "subtract"}),
        context_keywords=("unrealized", "gain", "loss", "harvest"),
    ),
    "tax.realized_stcg_inr": MetricSpec(
        metric_id="tax.realized_stcg_inr",
        canonical_unit="INR",
        permitted_dimensions=frozenset({"INR"}),
        scope="tax_lot",
        evaluation_period_required=True,
        permitted_source_types=frozenset({"tax_lots", "dag_capability"}),
        permitted_derivations=frozenset({"add", "subtract"}),
        context_keywords=("stcg", "short-term"),
    ),
    "tax.realized_ltcg_inr": MetricSpec(
        metric_id="tax.realized_ltcg_inr",
        canonical_unit="INR",
        permitted_dimensions=frozenset({"INR"}),
        scope="tax_lot",
        evaluation_period_required=True,
        permitted_source_types=frozenset({"tax_lots", "dag_capability"}),
        permitted_derivations=frozenset({"add", "subtract"}),
        context_keywords=("ltcg", "long-term"),
    ),
    "vda.exposure_pct": MetricSpec(
        metric_id="vda.exposure_pct",
        canonical_unit="PCT",
        permitted_dimensions=frozenset({"PCT"}),
        scope="portfolio",
        evaluation_period_required=False,
        permitted_source_types=frozenset({"positions", "dag_capability"}),
        permitted_derivations=frozenset(),
        context_keywords=("vda", "crypto", "exposure"),
    ),
    "vda.qualifying_consideration_inr": MetricSpec(
        metric_id="vda.qualifying_consideration_inr",
        canonical_unit="INR",
        permitted_dimensions=frozenset({"INR"}),
        scope="vda_transfer",
        evaluation_period_required=True,
        permitted_source_types=frozenset({"dag_capability"}),
        permitted_derivations=frozenset({"add"}),
        context_keywords=("194s", "consideration", "vda transfer", "tds"),
    ),
    "fx.exposure_pct": MetricSpec(
        metric_id="fx.exposure_pct",
        canonical_unit="PCT",
        permitted_dimensions=frozenset({"PCT"}),
        scope="currency",
        evaluation_period_required=False,
        permitted_source_types=frozenset({"fx", "positions", "dag_capability"}),
        permitted_derivations=frozenset(),
        context_keywords=("fx", "currency", "usd", "non-inr"),
    ),
}


class DerivationOperandInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_ref: str = Field(min_length=2, max_length=16)
    field_path: str = Field(min_length=1, max_length=120)
    expected_unit: ClaimUnit = "NONE"


class DerivationSpecInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["add", "subtract", "multiply", "divide", "pct_change"]
    operands: list[DerivationOperandInput] = Field(min_length=1, max_length=8)


class NumericClaimInput(BaseModel):
    """Model-facing numeric claim input; forbids model-supplied verification status."""

    model_config = ConfigDict(extra="forbid")

    metric_id: str = Field(min_length=3, max_length=80)
    claim_text: str = Field(min_length=1, max_length=500)
    value: Decimal
    unit: ClaimUnit
    evidence_refs: list[str] = Field(min_length=1, max_length=16)
    field_path: str | None = Field(default=None, max_length=120)
    scope: MetricScope | None = None
    evaluation_period: str | None = Field(default=None, max_length=64)
    is_derived: bool = False
    derivation: DerivationSpecInput | None = None
    tolerance: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))

    @field_validator("value")
    @classmethod
    def _check_finite_value(cls, v: Decimal) -> Decimal:
        if not v.is_finite():
            raise ValueError("value must be finite.")
        return v


class ValidatedNumericClaim(BaseModel):
    """Server-reconstructed validated claim; status is exclusively server-assigned."""

    model_config = ConfigDict(extra="forbid")

    metric_id: str
    claim_text: str
    value: Decimal
    unit: ClaimUnit
    evidence_refs: list[str]
    field_path: str | None = None
    scope: MetricScope | None = None
    evaluation_period: str | None = None
    is_derived: bool = False
    validation_status: Literal["verified_source", "verified_derived", "unverified"]
    validation_reason: str


class SpecialistModelOutput(BaseModel):
    """Strict model-facing specialist output schema (no validation_status allowed)."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1, max_length=4000)
    findings: list[str] = Field(default_factory=list, max_length=20)
    claims: list[NumericClaimInput] = Field(default_factory=list, max_length=32)
    limitations: list[str] = Field(default_factory=list, max_length=20)
    evidence_refs: list[str] = Field(default_factory=list, max_length=32)


class SpecialistArtifact(BaseModel):
    """Server-validated specialist artifact passed downstream and persisted in DB."""

    model_config = ConfigDict(extra="forbid")

    agent_code: str
    summary: str
    findings: list[str] = Field(default_factory=list)
    claims: list[ValidatedNumericClaim] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    inherited_degradation: bool = False
    ungrounded_prose_detected: bool = False
    ungrounded_prose_reasons: list[str] = Field(default_factory=list)


class ReviewerModelOutput(BaseModel):
    """Model-facing Independent Reviewer schema."""

    model_config = ConfigDict(extra="forbid")

    verdict: Literal["approved", "approved_with_caveats", "rejected_unverified"]
    mandatory_caveats: list[str] = Field(default_factory=list, max_length=20)
    policy_violations: list[str] = Field(default_factory=list, max_length=20)
    critique_summary: str = Field(min_length=1, max_length=4000)


class ReviewerVerdictOutput(BaseModel):
    """Immutable server-finalized Independent Reviewer verdict."""

    model_config = ConfigDict(extra="forbid")

    verdict: Literal["approved", "approved_with_caveats", "rejected_unverified"]
    unverified_claims_count: int = Field(ge=0)
    mandatory_caveats: list[str] = Field(default_factory=list)
    policy_violations: list[str] = Field(default_factory=list)
    critique_summary: str
    verdict_sha256: str


def canonical_dag_json(payload: dict[str, Any], *, max_chars: int = 16_000) -> str:
    """Sanitize, bound-check, and deterministically serialize a DAG payload."""
    sanitized = redact_data(payload)
    serialized = json.dumps(
        sanitized, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    if len(serialized) > max_chars:
        raise LlmResponseValidationError(
            f"DAG artifact exceeds max_output_chars ({len(serialized)} > {max_chars})."
        )
    return serialized


def compute_dag_sha256(payload: dict[str, Any], *, max_chars: int = 16_000) -> str:
    return hashlib.sha256(canonical_dag_json(payload, max_chars=max_chars).encode("utf-8")).hexdigest()


def validate_specialist_claims(
    claims: list[NumericClaimInput],
    *,
    evidence_entries: list[EvidenceLedgerEntry],
    research_run_id: UUID,
    user_id: UUID,
) -> tuple[list[ValidatedNumericClaim], int]:
    """Validate claims against METRIC_REGISTRY + Stage B3 validate_citations()."""
    by_code = {e.evidence_code: e for e in evidence_entries}
    validated: list[ValidatedNumericClaim] = []
    unverified_count = 0

    for item in claims:
        spec = METRIC_REGISTRY.get(item.metric_id)
        if spec is None:
            unverified_count += 1
            validated.append(
                ValidatedNumericClaim(
                    metric_id=item.metric_id,
                    claim_text=item.claim_text,
                    value=item.value,
                    unit=item.unit,
                    evidence_refs=list(item.evidence_refs),
                    field_path=item.field_path,
                    scope=item.scope,
                    evaluation_period=item.evaluation_period,
                    is_derived=item.is_derived,
                    validation_status="unverified",
                    validation_reason=f"Unknown metric_id {item.metric_id!r}.",
                )
            )
            continue

        # Enforce canonical unit, scope, evaluation_period, source_type, and derivation policy
        pre_fail_reason: str | None = None
        if item.unit != spec.canonical_unit:
            pre_fail_reason = (
                f"Metric {item.metric_id!r} requires unit {spec.canonical_unit!r}, got {item.unit!r}."
            )
        elif item.scope is not None and item.scope != spec.scope:
            pre_fail_reason = (
                f"Metric {item.metric_id!r} requires scope {spec.scope!r}, got {item.scope!r}."
            )
        elif spec.evaluation_period_required and not (
            item.evaluation_period and item.evaluation_period.strip()
        ):
            pre_fail_reason = f"Metric {item.metric_id!r} requires evaluation_period."
        elif item.is_derived:
            if item.derivation is None:
                pre_fail_reason = "Derived claim missing derivation specification."
            elif item.derivation.operation not in spec.permitted_derivations:
                pre_fail_reason = (
                    f"Derivation {item.derivation.operation!r} not permitted for {item.metric_id!r}."
                )
            elif item.unit not in spec.permitted_dimensions:
                pre_fail_reason = f"Output dimension {item.unit!r} not permitted for {item.metric_id!r}."

        if pre_fail_reason is None:
            for ref in item.evidence_refs:
                entry = by_code.get(ref)
                if entry is not None and entry.source_type not in spec.permitted_source_types:
                    pre_fail_reason = (
                        f"Evidence {ref!r} source_type {entry.source_type!r} not permitted for {item.metric_id!r}."
                    )
                    break

        if pre_fail_reason is not None:
            unverified_count += 1
            validated.append(
                ValidatedNumericClaim(
                    metric_id=item.metric_id,
                    claim_text=item.claim_text,
                    value=item.value,
                    unit=item.unit,
                    evidence_refs=list(item.evidence_refs),
                    field_path=item.field_path,
                    scope=item.scope or spec.scope,
                    evaluation_period=item.evaluation_period,
                    is_derived=item.is_derived,
                    validation_status="unverified",
                    validation_reason=pre_fail_reason,
                )
            )
            continue

        deriv = (
            DerivationSpec(
                operation=item.derivation.operation,
                operands=tuple(
                    DerivedOperand(
                        evidence_ref=op.evidence_ref,
                        field_path=op.field_path,
                        expected_unit=op.expected_unit,
                    )
                    for op in item.derivation.operands
                ),
            )
            if item.derivation is not None
            else None
        )
        nc = NumericClaim(
            claim_text=item.claim_text,
            evidence_refs=tuple(item.evidence_refs),
            value=item.value,
            unit=item.unit,
            field_path=item.field_path,
            is_derived=item.is_derived,
            derivation=deriv,
            tolerance=item.tolerance,
        )
        res = validate_citations(
            [nc],
            evidence_entries=evidence_entries,
            research_run_id=research_run_id,
            user_id=user_id,
        )
        detail = res.details[0]
        if detail.status == "unverified":
            unverified_count += 1
        validated.append(
            ValidatedNumericClaim(
                metric_id=item.metric_id,
                claim_text=item.claim_text,
                value=item.value,
                unit=item.unit,
                evidence_refs=list(item.evidence_refs),
                field_path=item.field_path,
                scope=item.scope or spec.scope,
                evaluation_period=item.evaluation_period,
                is_derived=item.is_derived,
                validation_status=detail.status,
                validation_reason=detail.reason,
            )
        )
    return validated, unverified_count


def _parse_numeric_token(
    *,
    num_str: str,
    prefix: str | None,
    sign: str | None,
    neg_paren: str | None,
    scale: str | None,
    unit: str | None,
) -> tuple[Decimal, ClaimUnit | None] | None:
    cleaned = num_str.replace(",", "")
    try:
        val = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not val.is_finite():
        return None

    if sign == "-" or neg_paren:
        val = -abs(val)

    if scale:
        s_low = scale.lower()
        if s_low.startswith("lakh"):
            val *= Decimal("100000")
        elif s_low.startswith("crore"):
            val *= Decimal("10000000")

    detected_unit: ClaimUnit | None = None
    if unit:
        u_low = unit.lower()
        if u_low == "%":
            detected_unit = "PCT"
        elif u_low == "bps":
            val = val / Decimal("100")
            detected_unit = "PCT"
        elif u_low == "inr":
            detected_unit = "INR"
        elif u_low == "usd":
            detected_unit = "USD"
        elif u_low.startswith("unit"):
            detected_unit = "QTY"
    if detected_unit is None and prefix:
        p_low = prefix.strip().lower()
        if p_low in {"₹", "inr"}:
            detected_unit = "INR"
        elif p_low in {"$", "usd"}:
            detected_unit = "USD"
    return val, detected_unit


def scan_ungrounded_prose_numbers(
    *,
    texts: list[str],
    validated_claims: list[ValidatedNumericClaim],
    evidence_entries: list[EvidenceLedgerEntry],
    known_isins: frozenset[str] = frozenset(),
) -> tuple[bool, list[str]]:
    """Contextually scan prose (including limitations) for ungrounded numeric assertions."""
    verified = [
        c for c in validated_claims if c.validation_status in {"verified_source", "verified_derived"}
    ]
    valid_evidence_codes = {e.evidence_code for e in evidence_entries}
    reasons: list[str] = []

    for text in texts:
        if not text:
            continue
        # Strip only allowlisted contextual tokens (dates, known ISINs, registered versions,
        # existing evidence codes, and allowlisted statutory references).
        scrubbed = _ISO_DATE_TIME_RE.sub(" ", text)

        def _isin_sub(m: re.Match[str]) -> str:
            return " " if m.group(0) in known_isins else m.group(0)

        scrubbed = _ISIN_RE.sub(_isin_sub, scrubbed)

        def _ev_sub(m: re.Match[str]) -> str:
            return " " if m.group(0) in valid_evidence_codes else m.group(0)

        scrubbed = _EVIDENCE_REF_RE.sub(_ev_sub, scrubbed)

        def _stat_sub(m: re.Match[str]) -> str:
            tok = " ".join(m.group(0).split())
            for allowed in ALLOWED_STATUTORY_REFS:
                if tok.lower() == allowed.lower():
                    return " "
            return m.group(0)

        scrubbed = _STATUTORY_REF_RE.sub(_stat_sub, scrubbed)
        for ver in REGISTERED_VERSION_TOKENS:
            scrubbed = re.sub(rf"\b{re.escape(ver)}\b", " ", scrubbed)

        lower_text = scrubbed.lower()
        # Expand ranges first so both endpoints are checked; collect matches
        for m in _RANGE_OR_NUM_RE.finditer(scrubbed):
            parsed = _parse_numeric_token(
                num_str=m.group("num"),
                prefix=m.group("prefix"),
                sign=m.group("sign"),
                neg_paren=m.group("neg_paren"),
                scale=m.group("scale"),
                unit=m.group("unit"),
            )
            if parsed is None:
                continue
            val, detected_unit = parsed
            # Check whether a verified claim matches value, unit, and metric semantic context
            window = lower_text[max(0, m.start() - 60) : min(len(lower_text), m.end() + 60)]
            matched = False
            for claim in verified:
                if abs(claim.value - val) > Decimal("0.01"):
                    continue
                if detected_unit is not None and claim.unit != detected_unit:
                    continue
                spec = METRIC_REGISTRY.get(claim.metric_id)
                if spec is None:
                    continue
                if any(kw in window for kw in spec.context_keywords):
                    matched = True
                    break
            if not matched:
                reasons.append(f"Ungrounded numeric prose assertion: {m.group(0).strip()!r}")

    return bool(reasons), reasons
