"""Immutable EvidenceLedgerService and precise numeric citation validator (Stage B3)."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai_core.errors import EvidenceValidationError, ToolFirewallError
from app.core.logging import redact_data
from app.db.models.ai_core import EvidenceLedgerEntry, ResearchRun

MAX_EVIDENCE_PAYLOAD_CHARS = 16_000

ClaimUnit = Literal["INR", "USD", "PCT", "QTY", "COUNT", "RATIO", "NONE"]

_EVIDENCE_CODE_RE = re.compile(r"^E([1-9][0-9]*)$")

_UNIT_BY_FIELD_HINT: tuple[tuple[str, ClaimUnit], ...] = (
    ("pct", "PCT"),
    ("percent", "PCT"),
    ("return", "PCT"),
    ("xirr", "PCT"),
    ("cagr", "PCT"),
    ("qty", "QTY"),
    ("quantity", "QTY"),
    ("shares", "QTY"),
    ("units", "QTY"),
    ("count", "COUNT"),
    ("ratio", "RATIO"),
    ("rate", "RATIO"),
    ("inr", "INR"),
    ("usd", "USD"),
    ("market_value", "INR"),
    ("cost_basis", "INR"),
    ("gain", "INR"),
    ("price", "INR"),
)


def _validate_json_safe(value: Any, *, depth: int = 0) -> Any:
    if depth > 32:
        raise ToolFirewallError("Evidence payload exceeds maximum nesting depth.")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ToolFirewallError("Non-finite float is forbidden in evidence payload.")
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ToolFirewallError("Non-finite Decimal is forbidden in evidence payload.")
        return str(value)
    if isinstance(value, str):
        if "\x00" in value:
            raise ToolFirewallError("NUL byte is forbidden in evidence payload.")
        return value
    if isinstance(value, list):
        return [_validate_json_safe(item, depth=depth + 1) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise ToolFirewallError("Evidence payload dict keys must be strings.")
            out[k] = _validate_json_safe(v, depth=depth + 1)
        return out
    raise ToolFirewallError(
        f"Unsupported type {type(value).__name__!r} in evidence payload."
    )


def prepare_sanitized_evidence_payload(
    raw_payload: dict[str, Any],
    *,
    max_chars: int = MAX_EVIDENCE_PAYLOAD_CHARS,
) -> tuple[dict[str, Any], str, str]:
    """Validate, redact, size-check (no silent truncation), canonically serialize, & hash."""
    if not isinstance(raw_payload, dict):
        raise ToolFirewallError("Evidence payload must be a JSON object.")
    validated = _validate_json_safe(raw_payload)
    sanitized = redact_data(validated)
    canonical_json = json.dumps(
        sanitized, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    if len(canonical_json) > max_chars:
        raise ToolFirewallError(
            f"Tool output exceeds maximum evidence size ({len(canonical_json)} > {max_chars} chars)."
        )
    data_sha256 = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
    return sanitized, canonical_json, data_sha256


@dataclass(frozen=True)
class RecordedEvidence:
    id: UUID
    research_run_id: UUID
    user_id: UUID
    evidence_code: str
    tool_name: str
    source_type: str
    source_ref: str
    data_sha256: str
    as_of_timestamp: datetime
    canonical_json: str


class EvidenceLedgerService:
    """Append-only EvidenceLedger service with FOR UPDATE sequential code allocation."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def record_evidence(
        self,
        *,
        user_id: UUID,
        research_run_id: UUID,
        tool_name: str,
        source_type: str,
        source_ref: str,
        raw_payload: dict[str, Any],
        as_of_timestamp: datetime | None = None,
    ) -> RecordedEvidence:
        """Lock owning ResearchRun, allocate next E<n>, hash, and persist atomically."""
        sanitized, canonical_json, data_sha256 = prepare_sanitized_evidence_payload(raw_payload)

        # Lock owning ResearchRun row to serialize E<n> allocation across concurrent tools.
        run = (
            await self._db.execute(
                select(ResearchRun)
                .where(
                    ResearchRun.id == research_run_id,
                    ResearchRun.user_id == user_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if run is None:
            raise EvidenceValidationError(
                "ResearchRun not found or does not belong to authenticated user."
            )
        if run.status != "running":
            raise EvidenceValidationError(
                f"Cannot record evidence for non-running research run (status={run.status!r})."
            )

        existing_codes = (
            await self._db.execute(
                select(EvidenceLedgerEntry.evidence_code).where(
                    EvidenceLedgerEntry.research_run_id == research_run_id,
                    EvidenceLedgerEntry.user_id == user_id,
                )
            )
        ).scalars().all()
        max_num = 0
        for code in existing_codes:
            m = _EVIDENCE_CODE_RE.fullmatch(code)
            if m:
                max_num = max(max_num, int(m.group(1)))
        next_code = f"E{max_num + 1}"

        as_of = as_of_timestamp or datetime.now(timezone.utc)
        entry = EvidenceLedgerEntry(
            research_run_id=research_run_id,
            user_id=user_id,
            evidence_code=next_code,
            tool_name=tool_name,
            source_type=source_type,
            source_ref=source_ref,
            data_sha256=data_sha256,
            as_of_timestamp=as_of,
            payload_json=sanitized,
        )
        self._db.add(entry)
        await self._db.flush()

        return RecordedEvidence(
            id=entry.id,
            research_run_id=entry.research_run_id,
            user_id=entry.user_id,
            evidence_code=entry.evidence_code,
            tool_name=entry.tool_name,
            source_type=entry.source_type,
            source_ref=entry.source_ref,
            data_sha256=entry.data_sha256,
            as_of_timestamp=entry.as_of_timestamp,
            canonical_json=canonical_json,
        )

    async def list_for_run(
        self, *, user_id: UUID, research_run_id: UUID
    ) -> list[EvidenceLedgerEntry]:
        """Return all immutable evidence entries for a user's research run."""
        rows = (
            await self._db.execute(
                select(EvidenceLedgerEntry)
                .where(
                    EvidenceLedgerEntry.research_run_id == research_run_id,
                    EvidenceLedgerEntry.user_id == user_id,
                )
                .order_by(EvidenceLedgerEntry.created_at.asc(), EvidenceLedgerEntry.id.asc())
            )
        ).scalars().all()
        return list(rows)


@dataclass(frozen=True)
class DerivedOperand:
    evidence_ref: str
    field_path: str
    expected_unit: ClaimUnit = "NONE"


@dataclass(frozen=True)
class DerivationSpec:
    operation: Literal["add", "subtract", "multiply", "divide", "pct_change"]
    operands: tuple[DerivedOperand, ...]


@dataclass(frozen=True)
class NumericClaim:
    claim_text: str
    evidence_refs: tuple[str, ...]
    value: Decimal
    unit: ClaimUnit = "NONE"
    field_path: str | None = None
    is_derived: bool = False
    derivation: DerivationSpec | None = None
    tolerance: Decimal = Decimal("0")


@dataclass(frozen=True)
class ClaimValidationDetail:
    claim_text: str
    status: Literal["verified_source", "verified_derived", "unverified"]
    reason: str


@dataclass(frozen=True)
class CitationCheckResult:
    all_verified: bool
    unverified_claims: tuple[str, ...]
    details: tuple[ClaimValidationDetail, ...]


def _infer_unit(path: str, sibling_currency: str | None) -> ClaimUnit:
    lower = path.lower()
    if sibling_currency and any(
        k in lower for k in ("value", "amount", "price", "cost", "gain", "pnl", "cash")
    ):
        ccy = sibling_currency.strip().upper()
        if ccy == "INR":
            return "INR"
        if ccy == "USD":
            return "USD"
    for hint, unit in _UNIT_BY_FIELD_HINT:
        if hint in lower:
            return unit
    return "NONE"


def _extract_numeric_candidates(
    obj: Any, *, prefix: str = "", sibling_currency: str | None = None
) -> list[tuple[str, Decimal, ClaimUnit]]:
    out: list[tuple[str, Decimal, ClaimUnit]] = []
    if isinstance(obj, dict):
        ccy = obj.get("currency") or obj.get("base_currency") or sibling_currency
        ccy_str = str(ccy) if isinstance(ccy, str) else sibling_currency
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else k
            out.extend(_extract_numeric_candidates(v, prefix=path, sibling_currency=ccy_str))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            out.extend(
                _extract_numeric_candidates(
                    item, prefix=f"{prefix}[{idx}]", sibling_currency=sibling_currency
                )
            )
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        try:
            dec = Decimal(str(obj))
            if dec.is_finite():
                out.append((prefix, dec, _infer_unit(prefix, sibling_currency)))
        except InvalidOperation:
            pass
    elif isinstance(obj, str):
        cleaned = obj.strip().replace(",", "")
        if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", cleaned):
            try:
                dec = Decimal(cleaned)
                if dec.is_finite():
                    out.append((prefix, dec, _infer_unit(prefix, sibling_currency)))
            except InvalidOperation:
                pass
    return out


def _lookup_field_path(payload: dict[str, Any], field_path: str) -> tuple[Any, str | None]:
    curr: Any = payload
    sibling_ccy: str | None = payload.get("currency") if isinstance(payload.get("currency"), str) else None
    for part in field_path.split("."):
        if isinstance(curr, dict) and part in curr:
            if isinstance(curr.get("currency"), str):
                sibling_ccy = curr["currency"]
            curr = curr[part]
        elif isinstance(curr, list):
            try:
                curr = curr[int(part)]
            except (ValueError, IndexError):
                return None, sibling_ccy
        else:
            return None, sibling_ccy
    return curr, sibling_ccy


def _validate_derived_dimensions(
    op_kind: str, operand_units: list[ClaimUnit], claim_unit: ClaimUnit
) -> str | None:
    """Enforce strict dimensional compatibility across all derivation operations."""
    if any(u == "NONE" for u in operand_units) or claim_unit == "NONE":
        return f"Derived {op_kind} requires explicit non-NONE operand and output units."

    if op_kind in ("add", "subtract"):
        if any(u != claim_unit for u in operand_units):
            return f"Derived {op_kind} operand units {operand_units} incompatible with {claim_unit}."
        return None

    if op_kind == "pct_change":
        if len(operand_units) != 2 or operand_units[0] != operand_units[1]:
            return f"Derived pct_change requires two operands with identical units, got {operand_units}."
        if claim_unit != "PCT":
            return f"Derived pct_change must use unit='PCT', got {claim_unit!r}."
        return None

    if op_kind == "multiply":
        if len(operand_units) != 2:
            return "Derived multiply requires exactly 2 operands."
        pair = frozenset(operand_units)
        valid_multiply: dict[frozenset[ClaimUnit], ClaimUnit] = {
            frozenset({"QTY", "INR"}): "INR",
            frozenset({"QTY", "USD"}): "USD",
            frozenset({"QTY", "RATIO"}): "QTY",
            frozenset({"INR", "RATIO"}): "INR",
            frozenset({"USD", "RATIO"}): "USD",
            frozenset({"COUNT"}): "COUNT",
        }
        expected_out = valid_multiply.get(pair)
        if expected_out is None or expected_out != claim_unit:
            return (
                f"Dimensionally invalid multiply: {operand_units[0]} * {operand_units[1]} -> {claim_unit}."
            )
        return None

    if op_kind == "divide":
        if len(operand_units) != 2:
            return "Derived divide requires exactly 2 operands."
        num_u, den_u = operand_units
        valid_divide: dict[tuple[ClaimUnit, ClaimUnit], ClaimUnit] = {
            ("INR", "INR"): "RATIO",
            ("USD", "USD"): "RATIO",
            ("QTY", "QTY"): "RATIO",
            ("COUNT", "COUNT"): "RATIO",
            ("INR", "QTY"): "INR",
            ("USD", "QTY"): "USD",
            ("INR", "COUNT"): "INR",
            ("USD", "COUNT"): "USD",
        }
        expected_out = valid_divide.get((num_u, den_u))
        if expected_out is None or expected_out != claim_unit:
            return f"Dimensionally invalid divide: {num_u} / {den_u} -> {claim_unit}."
        return None

    return f"Unsupported derivation operation {op_kind!r}."


def validate_citations(
    claims: list[NumericClaim],
    *,
    evidence_entries: list[EvidenceLedgerEntry],
    research_run_id: UUID,
    user_id: UUID,
) -> CitationCheckResult:
    """Validate numeric claims against current-run, owner-scoped EvidenceLedgerEntry rows."""
    by_code: dict[str, EvidenceLedgerEntry] = {}
    for entry in evidence_entries:
        if entry.research_run_id != research_run_id or entry.user_id != user_id:
            raise EvidenceValidationError(
                f"Evidence {entry.evidence_code!r} does not belong to current run/user."
            )
        by_code[entry.evidence_code] = entry

    details: list[ClaimValidationDetail] = []
    unverified: list[str] = []

    for claim in claims:
        if not claim.evidence_refs:
            unverified.append(claim.claim_text)
            details.append(
                ClaimValidationDetail(
                    claim_text=claim.claim_text,
                    status="unverified",
                    reason="Numeric claim has no evidence_refs.",
                )
            )
            continue

        missing_refs = [ref for ref in claim.evidence_refs if ref not in by_code]
        if missing_refs:
            unverified.append(claim.claim_text)
            details.append(
                ClaimValidationDetail(
                    claim_text=claim.claim_text,
                    status="unverified",
                    reason=f"Cited evidence refs not found in current run: {missing_refs}.",
                )
            )
            continue

        if claim.is_derived:
            if claim.derivation is None or len(claim.derivation.operands) < 2:
                unverified.append(claim.claim_text)
                details.append(
                    ClaimValidationDetail(
                        claim_text=claim.claim_text,
                        status="unverified",
                        reason="Derived claim missing explicit derivation spec or >= 2 operands.",
                    )
                )
                continue

            operand_vals: list[Decimal] = []
            operand_units: list[ClaimUnit] = []
            op_err: str | None = None
            for op in claim.derivation.operands:
                if op.evidence_ref not in claim.evidence_refs or op.evidence_ref not in by_code:
                    op_err = f"Operand evidence_ref {op.evidence_ref!r} not in cited current-run refs."
                    break
                entry = by_code[op.evidence_ref]
                raw_val, sib_ccy = _lookup_field_path(entry.payload_json, op.field_path)
                cands = _extract_numeric_candidates(
                    raw_val, prefix=op.field_path, sibling_currency=sib_ccy
                )
                if len(cands) != 1:
                    op_err = f"Operand {op.evidence_ref}:{op.field_path} did not resolve to a single numeric value."
                    break
                _p, op_val, op_unit = cands[0]
                if op.expected_unit != "NONE" and op_unit != op.expected_unit:
                    op_err = (
                        f"Operand {op.evidence_ref}:{op.field_path} unit {op_unit} != expected {op.expected_unit}."
                    )
                    break
                operand_vals.append(op_val)
                operand_units.append(op_unit)

            if op_err is not None:
                unverified.append(claim.claim_text)
                details.append(
                    ClaimValidationDetail(
                        claim_text=claim.claim_text,
                        status="unverified",
                        reason=op_err,
                    )
                )
                continue

            op_kind = claim.derivation.operation
            dim_err = _validate_derived_dimensions(op_kind, operand_units, claim.unit)
            if dim_err is not None:
                unverified.append(claim.claim_text)
                details.append(
                    ClaimValidationDetail(
                        claim_text=claim.claim_text,
                        status="unverified",
                        reason=dim_err,
                    )
                )
                continue

            computed: Decimal | None = None
            if op_kind == "add":
                computed = sum(operand_vals, Decimal("0"))
            elif op_kind == "subtract":
                computed = operand_vals[0] - sum(operand_vals[1:], Decimal("0"))
            elif op_kind == "multiply":
                computed = Decimal("1")
                for v in operand_vals:
                    computed *= v
            elif op_kind == "divide":
                if len(operand_vals) != 2 or operand_vals[1] == 0:
                    op_err = "Invalid divide operands or division by zero."
                else:
                    computed = operand_vals[0] / operand_vals[1]
            elif op_kind == "pct_change":
                if len(operand_vals) != 2 or operand_vals[0] == 0:
                    op_err = "Invalid pct_change operands or zero base."
                else:
                    computed = ((operand_vals[1] - operand_vals[0]) / operand_vals[0]) * Decimal("100")

            if op_err is not None or computed is None:
                unverified.append(claim.claim_text)
                details.append(
                    ClaimValidationDetail(
                        claim_text=claim.claim_text,
                        status="unverified",
                        reason=op_err or "Derivation failed.",
                    )
                )
                continue

            if abs(computed - claim.value) <= claim.tolerance:
                details.append(
                    ClaimValidationDetail(
                        claim_text=claim.claim_text,
                        status="verified_derived",
                        reason=f"Derived {op_kind} calculation verified ({computed}).",
                    )
                )
            else:
                unverified.append(claim.claim_text)
                details.append(
                    ClaimValidationDetail(
                        claim_text=claim.claim_text,
                        status="unverified",
                        reason=f"Derived {op_kind} computed {computed} != claimed {claim.value}.",
                    )
                )
            continue

        matched = False
        for ref in claim.evidence_refs:
            entry = by_code[ref]
            if claim.field_path is not None:
                raw_val, sib_ccy = _lookup_field_path(entry.payload_json, claim.field_path)
                candidates = _extract_numeric_candidates(
                    raw_val, prefix=claim.field_path, sibling_currency=sib_ccy
                )
            else:
                candidates = _extract_numeric_candidates(entry.payload_json)

            for _path, cand_val, cand_unit in candidates:
                if abs(cand_val - claim.value) <= claim.tolerance:
                    if claim.unit == "NONE" or cand_unit == claim.unit:
                        matched = True
                        break
            if matched:
                break

        if matched:
            details.append(
                ClaimValidationDetail(
                    claim_text=claim.claim_text,
                    status="verified_source",
                    reason="Source numeric value and unit matched cited evidence.",
                )
            )
        else:
            unverified.append(claim.claim_text)
            details.append(
                ClaimValidationDetail(
                    claim_text=claim.claim_text,
                    status="unverified",
                    reason="Value or unit did not match any cited evidence field.",
                )
            )

    return CitationCheckResult(
        all_verified=len(unverified) == 0,
        unverified_claims=tuple(unverified),
        details=tuple(details),
    )
