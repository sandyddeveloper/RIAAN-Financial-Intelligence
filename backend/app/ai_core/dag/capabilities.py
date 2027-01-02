"""Deterministic read-only financial capabilities & server-derived Section 194S classifier (Stage C1)."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.services.query_service import (
    MarketDataQueryService,
    ProjectionQueryService,
)
from app.accounting.services.tax_lot_query_service import TaxLotQueryService
from app.accounting.tax_rules import (
    SUPPORTED_TAX_RULE_VERSIONS,
    TAX_RULE_VALIDITY_WINDOWS,
)
from app.ai_core.errors import EvidenceValidationError
from app.ai_core.tools.registry import ToolDefinition, ToolExecutionContext, ToolRegistry
from app.api.deps import AuthenticatedContext
from app.config.settings import Settings
from app.core.audit import append_audit_event, verify_audit_chain
from app.core.exceptions import AuthorizationError
from app.core.logging import redact_text
from app.db.models.accounting import (
    AssetCategory,
    ExternalImport,
    FinancialInstrument,
    ImportRecord,
    PositionSnapshot,
    Transaction,
    TransactionEntry,
)
from app.db.models.audit import AuditEvent
from app.db.models.user import AuthSession, User

CLASSIFIER_194S_VERSION = "in_194s_classifier_v1"
EQUITY_CONCENTRATION_THRESHOLD_PCT = Decimal("15")
_EQUITY_ASSET_GROUPS = frozenset({"equity"})
_VDA_ASSET_GROUPS = frozenset({"crypto", "crypto_vda", "vda"})
_FY_RE = re.compile(r"^FY\s+(\d{4})-(\d{2})$")


class PortfolioBreakdownArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include_zero: bool = False


class TaxAgingAndHarvestingArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evaluation_date: date | None = None
    tax_rule_version: str = Field(default="in_2025_v1", min_length=1, max_length=32)


class Vda194SAssessmentArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    financial_year: str = Field(default="FY 2025-26", min_length=9, max_length=10)

    @field_validator("financial_year")
    @classmethod
    def _validate_fy(cls, value: str) -> str:
        cleaned = " ".join(value.strip().split())
        if not _FY_RE.fullmatch(cleaned):
            raise ValueError("financial_year must match 'FY YYYY-YY' (e.g. 'FY 2025-26').")
        return cleaned


def _parse_indian_fy_window(financial_year: str) -> tuple[date, date]:
    m = _FY_RE.fullmatch(" ".join(financial_year.strip().split()))
    if not m:
        raise ValueError(f"Invalid Indian financial year: {financial_year!r}")
    start_year = int(m.group(1))
    end_suffix = int(m.group(2))
    if (start_year + 1) % 100 != end_suffix:
        raise ValueError(f"Inconsistent Indian financial year: {financial_year!r}")
    return date(start_year, 4, 1), date(start_year + 1, 3, 31)


class MarketRegimeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instrument_id: str
    lookback_days: int = Field(default=90, ge=5, le=365)


_LEGAL_FACT_KEYS = (
    "txn_type",
    "beneficial_ownership_changed",
    "transferor",
    "transferee",
    "legal_payer",
    "legal_payee",
    "payer_classification",
    "payee_residency",
    "consideration_paid_or_payable_inr",
)


def compute_vda_legal_facts_sha256(facts: dict[str, Any]) -> str:
    """Compute canonical SHA-256 of the exact legal facts covered by verification."""
    canonical_subset = {k: facts.get(k) for k in _LEGAL_FACT_KEYS}
    raw = json.dumps(canonical_subset, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class HumanLegalReviewDecision(BaseModel):
    """Explicit auditable human-verifier review decision & independently confirmed legal facts."""

    model_config = ConfigDict(extra="forbid")

    document_authenticity_confirmed: bool
    reviewed_evidence_summary: str = Field(min_length=10, max_length=1000)
    confirmed_facts: dict[str, Any]


def _extract_and_verify_legal_document(
    document_bytes: bytes,
    *,
    issuer_hmac_key: bytes | None = None,
) -> tuple[dict[str, Any], Literal["hmac_sha256_issuer_verified", "authorized_human_review"]]:
    """Parse supporting document bytes & verify cryptographic issuer signature if key is configured."""
    try:
        parsed = json.loads(document_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise EvidenceValidationError(
            "Supporting legal document must be a valid UTF-8 structured JSON attestation."
        ) from exc
    if not isinstance(parsed, dict):
        raise EvidenceValidationError("Supporting legal document must be a JSON object.")
    doc_facts = parsed.get("legal_facts")
    if not isinstance(doc_facts, dict):
        raise EvidenceValidationError("Supporting legal document missing 'legal_facts' object.")

    if issuer_hmac_key is not None:
        sig = str(parsed.get("issuer_hmac_sha256") or "").strip().lower()
        canonical_facts = json.dumps(
            {k: doc_facts.get(k) for k in _LEGAL_FACT_KEYS},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        expected_sig = hmac.new(issuer_hmac_key, canonical_facts, hashlib.sha256).hexdigest()
        if not sig or not hmac.compare_digest(sig, expected_sig):
            raise EvidenceValidationError(
                "Supporting legal document failed cryptographic issuer_hmac_sha256 authentication."
            )
        return doc_facts, "hmac_sha256_issuer_verified"

    return doc_facts, "authorized_human_review"


def _validate_substantiated_legal_facts(
    facts: dict[str, Any], *, ledger_gross_inr: Decimal
) -> None:
    """Reject fabricated, contradictory, or unsupported legal assertions even if hash matches."""
    txn_type = str(facts.get("txn_type") or "").strip().lower()
    beneficial_changed = facts.get("beneficial_ownership_changed")
    if txn_type in {"self_custody_transfer", "wallet_transfer"} and beneficial_changed is False:
        return

    transferor = str(facts.get("transferor") or "").strip()
    transferee = str(facts.get("transferee") or "").strip()
    legal_payer = str(facts.get("legal_payer") or "").strip()
    legal_payee = str(facts.get("legal_payee") or "").strip()
    payer_class = str(facts.get("payer_classification") or "").strip().lower()
    payee_residency = str(facts.get("payee_residency") or "").strip().lower()
    raw_cons = facts.get("consideration_paid_or_payable_inr")

    if (
        beneficial_changed is not True
        or not transferor
        or not transferee
        or transferor.lower() == transferee.lower()
        or not legal_payer
        or not legal_payee
        or legal_payer.lower() == legal_payee.lower()
        or payer_class not in {"specified_person", "other"}
        or payee_residency not in {"resident", "non_resident"}
        or raw_cons is None
    ):
        raise EvidenceValidationError(
            "Supporting document legal assertions are incomplete or contradictory (e.g. identical payer/payee)."
        )
    try:
        cons_dec = Decimal(str(raw_cons))
    except Exception as exc:
        raise EvidenceValidationError("Invalid consideration amount in legal document.") from exc
    if cons_dec <= Decimal("0") or abs(cons_dec - ledger_gross_inr) > Decimal("0.01"):
        raise EvidenceValidationError(
            "Supporting document consideration is non-positive or contradicts persisted ledger amount."
        )


class VdaLegalVerificationService:
    """Server-side controlled VDA legal-evidence verifier with auth, authenticity, & row locking."""

    def __init__(self, db: AsyncSession, *, settings: Settings) -> None:
        self._db = db
        self._settings = settings

    async def verify_and_attest(
        self,
        *,
        auth_ctx: AuthenticatedContext,
        transaction_id: UUID,
        document_bytes: bytes,
        review_decision: HumanLegalReviewDecision,
        trusted_issuer_id: str | None = None,
    ) -> AuditEvent:
        """Authenticate verifier, verify document authenticity & legal facts, & append AuditEvent."""
        if not document_bytes:
            raise EvidenceValidationError("Supporting legal document bytes cannot be empty.")
        if review_decision.document_authenticity_confirmed is not True:
            raise EvidenceValidationError(
                "Verifier did not confirm supporting document authenticity."
            )

        # Verify active authenticated session & server-configured verifier allowlist
        now = datetime.now(timezone.utc)
        sess = (
            await self._db.execute(
                select(AuthSession).where(
                    AuthSession.id == auth_ctx.session.id,
                    AuthSession.user_id == auth_ctx.user.id,
                )
            )
        ).scalar_one_or_none()
        if sess is None or sess.revoked_at is not None or sess.expires_at <= now:
            raise AuthorizationError("Verifier session is invalid or revoked.")

        verifier = (
            await self._db.execute(select(User).where(User.id == auth_ctx.user.id))
        ).scalar_one_or_none()
        if verifier is None or not verifier.is_active:
            raise AuthorizationError("Verifier account is inactive or missing.")

        if verifier.id not in self._settings.vda_authorized_verifier_uuids:
            raise AuthorizationError(
                "Authenticated user is not in server-configured vda_authorized_verifier_ids."
            )

        # Lock Transaction row BEFORE duplicate-attestation check & append_audit_event (C-41 P2)
        tx = (
            await self._db.execute(
                select(Transaction)
                .where(Transaction.id == transaction_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if tx is None:
            raise EvidenceValidationError("Transaction not found for legal verification.")

        if verifier.id == tx.user_id:
            raise AuthorizationError(
                "Portfolio owner is forbidden from self-attesting VDA legal evidence."
            )

        if tx.import_id is None or tx.import_record_id is None:
            raise EvidenceValidationError(
                "Transaction lacks linked ExternalImport and ImportRecord for legal verification."
            )

        ei = (
            await self._db.execute(
                select(ExternalImport).where(
                    ExternalImport.id == tx.import_id,
                    ExternalImport.user_id == tx.user_id,
                    ExternalImport.portfolio_id == tx.portfolio_id,
                )
            )
        ).scalar_one_or_none()
        ir = (
            await self._db.execute(
                select(ImportRecord).where(
                    ImportRecord.id == tx.import_record_id,
                    ImportRecord.import_id == tx.import_id,
                    ImportRecord.user_id == tx.user_id,
                    ImportRecord.portfolio_id == tx.portfolio_id,
                    ImportRecord.status == "COMMITTED",
                    ImportRecord.posted_txn_id == tx.id,
                )
            )
        ).scalar_one_or_none()
        if ei is None or ir is None or not isinstance(ir.normalized_json, dict):
            raise EvidenceValidationError("Committed ImportRecord/ExternalImport linkage not found.")

        # Authenticate document bytes against ExternalImport.file_sha256 & optional issuer HMAC
        actual_doc_sha256 = hashlib.sha256(document_bytes).hexdigest()
        if actual_doc_sha256 != ei.file_sha256:
            raise EvidenceValidationError(
                "Supporting document bytes do not match ExternalImport.file_sha256."
            )

        server_issuer_key: bytes | None = None
        normalized_issuer_id: str | None = None
        if trusted_issuer_id is not None:
            normalized_issuer_id = trusted_issuer_id.strip()
            server_issuer_key = self._settings.vda_trusted_issuer_hmac_keys.get(
                normalized_issuer_id
            )
            if server_issuer_key is None:
                raise EvidenceValidationError(
                    f"Untrusted or unconfigured VDA issuer_id {normalized_issuer_id!r}."
                )

        doc_facts, auth_method = _extract_and_verify_legal_document(
            document_bytes, issuer_hmac_key=server_issuer_key
        )
        ledger_gross_inr = Decimal(str(tx.gross_amount)) * Decimal(str(tx.fx_rate_to_base))
        _validate_substantiated_legal_facts(doc_facts, ledger_gross_inr=ledger_gross_inr)

        for key in _LEGAL_FACT_KEYS:
            if doc_facts.get(key) != ir.normalized_json.get(key):
                raise EvidenceValidationError(
                    f"Supporting document legal fact {key!r} does not match ImportRecord.normalized_json."
                )
            if review_decision.confirmed_facts.get(key) != doc_facts.get(key):
                raise EvidenceValidationError(
                    f"Verifier confirmed_facts[{key!r}] does not match supporting document."
                )

        # Prevent silent superseding atomically under the Transaction FOR UPDATE lock
        existing_ae = (
            await self._db.execute(
                select(AuditEvent.id).where(
                    AuditEvent.event_type == "vda_legal_evidence_verified",
                    AuditEvent.resource_type == "transaction",
                    AuditEvent.resource_id == str(tx.id),
                )
            )
        ).scalar_one_or_none()
        if existing_ae is not None:
            raise EvidenceValidationError(
                "Legal attestation already exists for this transaction and cannot be superseded."
            )

        facts_sha = compute_vda_legal_facts_sha256(doc_facts)
        return await append_audit_event(
            self._db,
            event_type="vda_legal_evidence_verified",
            actor_type="user",
            actor_id=verifier.id,
            resource_type="transaction",
            resource_id=str(tx.id),
            action_metadata={
                "import_id": str(ei.id),
                "import_record_id": str(ir.id),
                "document_sha256": actual_doc_sha256,
                "verified_facts_sha256": facts_sha,
                "verifier_role": "authorized_independent_verifier",
                "document_authenticity_confirmed": True,
                "document_authenticity_method": auth_method,
                "trusted_issuer_id": normalized_issuer_id,
                "reviewed_evidence_summary": redact_text(
                    review_decision.reviewed_evidence_summary.strip()
                ),
                "classifier_rule_version": CLASSIFIER_194S_VERSION,
            },
        )


def classify_vda_transfer_194s(
    record: dict[str, Any],
) -> tuple[Literal["qualifying_transfer_for_consideration", "non_qualifying_transfer", "indeterminate"], str]:
    """Server-derived tri-state Section 194S classification; requires immutable AuditEvent attestation."""
    # C-41: Never allow ImportRecord.normalized_json to self-attest legal verification.
    # Verification must come from a separate immutable AuditEvent (`verified_attestation`)
    # whose `verified_facts_sha256` cryptographically matches the exact legal facts below.
    verified_evidence = record.get("verified_evidence")
    attestation = record.get("verified_attestation")
    if not isinstance(verified_evidence, dict) or not verified_evidence:
        return (
            "indeterminate",
            "No committed ImportRecord legal evidence corroborates the nature or parties of this transaction.",
        )
    if not isinstance(attestation, dict):
        return (
            "indeterminate",
            "Imported/normalized data lacks independent immutable AuditEvent legal verification.",
        )
    doc_sha = str(attestation.get("document_sha256") or "").strip()
    facts_sha = str(attestation.get("verified_facts_sha256") or "").strip()
    event_id = str(attestation.get("attestation_event_id") or "").strip()
    if (
        len(doc_sha) != 64
        or len(facts_sha) != 64
        or not event_id
        or compute_vda_legal_facts_sha256(verified_evidence) != facts_sha
    ):
        return (
            "indeterminate",
            "Legal-evidence attestation hash mismatch or missing document provenance.",
        )

    txn_type = str(verified_evidence.get("txn_type") or "").strip().lower()
    beneficial_changed = verified_evidence.get("beneficial_ownership_changed")
    transferor = str(verified_evidence.get("transferor") or "").strip()
    transferee = str(verified_evidence.get("transferee") or "").strip()
    legal_payer = str(verified_evidence.get("legal_payer") or "").strip()
    legal_payee = str(verified_evidence.get("legal_payee") or "").strip()
    payer_class = str(verified_evidence.get("payer_classification") or "").strip().lower()
    payee_residency = str(verified_evidence.get("payee_residency") or "").strip().lower()
    raw_consideration = verified_evidence.get("consideration_paid_or_payable_inr")

    # Non-qualifying check runs AFTER verified-evidence gate
    if txn_type in {"self_custody_transfer", "wallet_transfer"} and beneficial_changed is False:
        return (
            "non_qualifying_transfer",
            "Verified internal/self-custody movement with beneficial_ownership_changed=False.",
        )

    if txn_type in {"exchange_withdrawal", "withdrawal"} and beneficial_changed is not True:
        return (
            "indeterminate",
            "Exchange withdrawal lacks verified beneficial-ownership transfer and counterparty evidence.",
        )

    if (
        beneficial_changed is True
        and transferor
        and transferee
        and legal_payer
        and legal_payee
        and payer_class in {"specified_person", "other"}
        and payee_residency in {"resident", "non_resident"}
        and raw_consideration is not None
    ):
        try:
            cons_dec = Decimal(str(raw_consideration))
            ledger_amt = record.get("ledger_gross_inr")
            if ledger_amt is not None and abs(Decimal(str(ledger_amt)) - cons_dec) > Decimal("0.01"):
                return (
                    "indeterminate",
                    "Verified consideration contradicts persisted ledger transaction amount.",
                )
            if cons_dec > Decimal("0"):
                if payee_residency == "non_resident":
                    return (
                        "non_qualifying_transfer",
                        "Verified transfer to a non-resident payee; excluded from Section 194S (applies only to resident payees).",
                    )
                return (
                    "qualifying_transfer_for_consideration",
                    "Verified transfer of beneficial ownership for positive consideration corroborated by evidence.",
                )
        except Exception:
            pass

    return (
        "indeterminate",
        "Missing or contradictory legal-party, beneficial-ownership, or consideration evidence.",
    )


def evaluate_vda_194s_aggregation(
    *,
    financial_year: str,
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    """Aggregate qualifying VDA transfers by legal_payer+payee+residency+FY; never infer payer from owner."""
    if not records:
        return {
            "financial_year": financial_year,
            "classifier_rule_version": CLASSIFIER_194S_VERSION,
            "tds_applicable": None,
            "tds_deducted_inr": None,
            "tds_deposited_confirmed": None,
            "qualifying_consideration_inr": "0",
            "aggregations": [],
            "limitations": [
                "No qualifying VDA transfer consideration records available; Section 194S applicability is indeterminate."
            ],
        }

    buckets: dict[tuple[str, str, str, str, str], Decimal] = {}
    limitations: list[str] = []
    classifications: list[dict[str, Any]] = []
    indeterminate_count = 0
    non_qualifying_count = 0
    deducted_total = Decimal("0")
    has_deducted = False
    deposited_all: bool | None = None

    non_resident_limitation = (
        "Non-resident payee consideration is excluded from Section 194S threshold aggregation "
        "(Section 194S applies only to payments to a resident)."
    )

    fy_start, fy_end = _parse_indian_fy_window(financial_year)

    for rec in records:
        raw_date = rec.get("trade_date")
        tx_date = raw_date if isinstance(raw_date, date) else None
        if isinstance(raw_date, str):
            try:
                tx_date = date.fromisoformat(raw_date)
            except ValueError:
                tx_date = None
        if tx_date is None or not (fy_start <= tx_date <= fy_end):
            indeterminate_count += 1
            msg = "Transaction missing valid trade_date within requested financial year."
            limitations.append(msg)
            classifications.append(
                {
                    "transaction_id": str(rec.get("transaction_id") or ""),
                    "trade_date": tx_date.isoformat() if tx_date else None,
                    "classification": "indeterminate",
                    "classifier_rule_version": CLASSIFIER_194S_VERSION,
                    "provenance": rec.get("source_type"),
                    "rationale": msg,
                }
            )
            continue

        cls_status, reason = classify_vda_transfer_194s(rec)
        classifications.append(
            {
                "transaction_id": str(rec.get("transaction_id") or ""),
                "trade_date": tx_date.isoformat(),
                "classification": cls_status,
                "classifier_rule_version": CLASSIFIER_194S_VERSION,
                "provenance": rec.get("source_type"),
                "supporting_evidence_ref": rec.get("supporting_evidence_ref"),
                "import_id": str(rec["import_id"]) if rec.get("import_id") is not None else None,
                "rationale": reason,
            }
        )
        if cls_status == "non_qualifying_transfer":
            non_qualifying_count += 1
            ve_nq = rec.get("verified_evidence") if isinstance(rec.get("verified_evidence"), dict) else {}
            if (
                str(ve_nq.get("payee_residency") or "").strip().lower() == "non_resident"
                and non_resident_limitation not in limitations
            ):
                limitations.append(non_resident_limitation)
            continue
        if cls_status == "indeterminate":
            indeterminate_count += 1
            limitations.append(reason)
            continue

        ve = rec.get("verified_evidence") if isinstance(rec.get("verified_evidence"), dict) else {}
        if str(ve.get("payee_residency") or "").strip().lower() != "resident":
            non_qualifying_count += 1
            if non_resident_limitation not in limitations:
                limitations.append(non_resident_limitation)
            continue
        key = (
            str(ve["legal_payer"]).strip(),
            str(ve["legal_payee"]).strip(),
            str(ve["payee_residency"]).strip().lower(),
            financial_year,
            str(ve["payer_classification"]).strip().lower(),
        )
        cons = Decimal(str(ve["consideration_paid_or_payable_inr"]))
        buckets[key] = buckets.get(key, Decimal("0")) + cons
        if rec.get("tds_deducted_inr") is not None:
            deducted_total += Decimal(str(rec["tds_deducted_inr"]))
            has_deducted = True
        if rec.get("tds_deposited_confirmed") is not None:
            val_dep = bool(rec["tds_deposited_confirmed"])
            deposited_all = val_dep if deposited_all is None else (deposited_all and val_dep)

    if indeterminate_count > 0 or (not buckets and non_qualifying_count == 0):
        return {
            "financial_year": financial_year,
            "classifier_rule_version": CLASSIFIER_194S_VERSION,
            "tds_applicable": None,
            "tds_deducted_inr": str(deducted_total) if has_deducted else None,
            "tds_deposited_confirmed": deposited_all,
            "qualifying_consideration_inr": str(sum(buckets.values(), Decimal("0"))),
            "classifications": classifications,
            "aggregations": [
                {
                    "legal_payer": k[0],
                    "legal_payee": k[1],
                    "payee_residency": k[2],
                    "financial_year": k[3],
                    "payer_classification": k[4],
                    "total_consideration_inr": str(total),
                }
                for k, total in buckets.items()
            ],
            "limitations": limitations
            or ["Insufficient qualifying VDA transfer records for Section 194S determination."],
        }

    if not buckets:
        return {
            "financial_year": financial_year,
            "classifier_rule_version": CLASSIFIER_194S_VERSION,
            "tds_applicable": False,
            "tds_deducted_inr": str(deducted_total) if has_deducted else None,
            "tds_deposited_confirmed": deposited_all,
            "qualifying_consideration_inr": "0",
            "classifications": classifications,
            "aggregations": [],
            "limitations": limitations,
        }

    any_applicable = False
    agg_out: list[dict[str, Any]] = []
    for k, total in buckets.items():
        threshold = Decimal("50000") if k[4] == "specified_person" else Decimal("10000")
        exceeds = total > threshold
        if exceeds:
            any_applicable = True
        agg_out.append(
            {
                "legal_payer": k[0],
                "legal_payee": k[1],
                "payee_residency": k[2],
                "financial_year": k[3],
                "payer_classification": k[4],
                "threshold_inr": str(threshold),
                "total_consideration_inr": str(total),
                "exceeds_threshold": exceeds,
            }
        )

    return {
        "financial_year": financial_year,
        "classifier_rule_version": CLASSIFIER_194S_VERSION,
        "tds_applicable": any_applicable,
        "tds_deducted_inr": str(deducted_total) if has_deducted else None,
        "tds_deposited_confirmed": deposited_all,
        "qualifying_consideration_inr": str(sum(buckets.values(), Decimal("0"))),
        "classifications": classifications,
        "aggregations": agg_out,
        "limitations": limitations,
    }


def build_dag_read_only_tool_registry(
    db: AsyncSession,
    *,
    authorized_vda_verifiers: frozenset[UUID] = frozenset(),
) -> ToolRegistry:
    """Build ToolRegistry with Phase A base tools + Stage C1 deterministic capabilities."""
    from app.ai_core.tools.read_only_tools import build_default_read_only_tool_registry

    registry = build_default_read_only_tool_registry(db)
    proj_svc = ProjectionQueryService(db)
    lot_svc = TaxLotQueryService(db)
    mkt_svc = MarketDataQueryService(db)

    async def _portfolio_breakdown(ctx: ToolExecutionContext, args: BaseModel) -> dict[str, Any]:
        assert isinstance(args, PortfolioBreakdownArgs)
        assert ctx.portfolio_id is not None
        snap_rows = (
            await db.execute(
                select(PositionSnapshot).where(
                    PositionSnapshot.user_id == ctx.user_id,
                    PositionSnapshot.portfolio_id == ctx.portfolio_id,
                    PositionSnapshot.is_latest.is_(True),
                )
            )
        ).scalars().all()
        if not args.include_zero:
            snap_rows = [s for s in snap_rows if Decimal(str(s.quantity)) != Decimal("0")]

        val = await proj_svc.get_latest_valuation(user_id=ctx.user_id, portfolio_id=ctx.portfolio_id)
        inst_ids = [s.instrument_id for s in snap_rows]
        inst_map: dict[Any, tuple[FinancialInstrument, AssetCategory]] = {}
        if inst_ids:
            rows = (
                await db.execute(
                    select(FinancialInstrument, AssetCategory)
                    .join(AssetCategory, AssetCategory.id == FinancialInstrument.category_id)
                    .where(FinancialInstrument.id.in_(inst_ids))
                )
            ).all()
            inst_map = {inst.id: (inst, cat) for inst, cat in rows}

        # C-42: Compute market values strictly from authoritative PositionSnapshot.market_value_base;
        # never substitute cost basis and never present concentration/HHI as authoritative when
        # holdings are missing from the denominator or valuation dates/currencies are inconsistent.
        limitations: list[str] = []
        valued_items: list[tuple[PositionSnapshot, FinancialInstrument | None, AssetCategory | None, Decimal]] = []
        incomplete_positions: list[str] = []
        total_mv = Decimal("0")
        as_of_dates: set[date] = set()
        base_currencies: set[str] = set()
        for s in snap_rows:
            as_of_dates.add(s.as_of_date)
            base_currencies.add(s.base_currency)
            pair = inst_map.get(s.instrument_id)
            inst = pair[0] if pair else None
            cat = pair[1] if pair else None
            qty_dec = Decimal(str(s.quantity))
            if qty_dec < Decimal("0"):
                sym = inst.canonical_symbol if inst else str(s.instrument_id)
                incomplete_positions.append(sym)
                limitations.append(
                    f"Negative/short position quantity detected for {sym}; concentration metrics unavailable."
                )
                continue
            if (
                s.market_value_base is None
                or s.freshness_status not in {"FRESH", "DELAYED"}
                or s.valuation_status != "COMPLETE"
            ):
                sym = inst.canonical_symbol if inst else str(s.instrument_id)
                incomplete_positions.append(sym)
                continue
            mv = Decimal(str(s.market_value_base))
            if mv < Decimal("0"):
                sym = inst.canonical_symbol if inst else str(s.instrument_id)
                incomplete_positions.append(sym)
                limitations.append(
                    f"Negative market value detected for {sym}; concentration metrics unavailable."
                )
                continue
            total_mv += mv
            valued_items.append((s, inst, cat, mv))

        consistent_context = len(as_of_dates) <= 1 and len(base_currencies) <= 1
        if not consistent_context:
            limitations.append(
                "Position snapshots span inconsistent valuation dates or base currencies; concentration metrics unavailable."
            )
        if incomplete_positions:
            limitations.append(
                f"Authoritative market value/FX unavailable or incomplete for: {', '.join(sorted(incomplete_positions))}; portfolio-wide concentration and HHI marked unavailable."
            )

        concentration_complete = (
            consistent_context and not incomplete_positions and total_mv > Decimal("0")
        )
        items: list[dict[str, Any]] = []
        hhi = Decimal("0")
        concentration_flags: list[dict[str, Any]] = []
        for s, inst, cat, mv in valued_items:
            asset_group = (cat.asset_group if cat else "unknown").lower()
            asset_class = (cat.code if cat else "unknown").lower()
            weight_pct_str: str | None = None
            if concentration_complete:
                weight_pct = (mv / total_mv * Decimal("100")).quantize(Decimal("0.01"))
                weight_pct_str = str(weight_pct)
                w_frac = weight_pct / Decimal("100")
                hhi += w_frac * w_frac
                if asset_group in _EQUITY_ASSET_GROUPS and weight_pct > EQUITY_CONCENTRATION_THRESHOLD_PCT:
                    concentration_flags.append(
                        {
                            "instrument_id": str(s.instrument_id),
                            "symbol": inst.canonical_symbol if inst else None,
                            "asset_class": asset_class,
                            "weight_pct": weight_pct_str,
                            "threshold_pct": str(EQUITY_CONCENTRATION_THRESHOLD_PCT),
                        }
                    )
            items.append(
                {
                    "instrument_id": str(s.instrument_id),
                    "symbol": inst.canonical_symbol if inst else None,
                    "asset_group": asset_group,
                    "asset_class": asset_class,
                    "currency": s.base_currency,
                    "as_of_date": s.as_of_date.isoformat(),
                    "quantity": str(s.quantity),
                    "market_value_base": str(mv),
                    "freshness_status": s.freshness_status,
                    "weight_pct": weight_pct_str,
                }
            )
        return {
            "holdings_count": len(snap_rows),
            "valued_holdings_count": len(valued_items),
            "incomplete_positions": sorted(incomplete_positions),
            "concentration_status": "complete" if concentration_complete else "unavailable",
            "total_market_value_inr": str(total_mv) if concentration_complete else None,
            "valued_subtotal_inr": str(total_mv),
            "valuation_total_market_value_base": str(val.total_market_value) if val else None,
            "hhi_concentration": str(hhi.quantize(Decimal("0.0001"))) if concentration_complete else None,
            "equity_concentration_threshold_pct": str(EQUITY_CONCENTRATION_THRESHOLD_PCT),
            "concentration_flags": concentration_flags,
            "positions": items,
            "limitations": limitations,
        }

    async def _tax_aging_and_harvesting(
        ctx: ToolExecutionContext, args: BaseModel
    ) -> dict[str, Any]:
        assert isinstance(args, TaxAgingAndHarvestingArgs)
        assert ctx.portfolio_id is not None
        eval_date = args.evaluation_date or datetime.now(timezone.utc).date()
        rule_ver = args.tax_rule_version
        if rule_ver not in SUPPORTED_TAX_RULE_VERSIONS:
            return {
                "is_estimate": True,
                "evaluation_date": eval_date.isoformat(),
                "tax_rule_version": rule_ver,
                "limitations": [f"Unsupported tax_rule_version {rule_ver!r}."],
            }
        eff_from, eff_to = TAX_RULE_VALIDITY_WINDOWS[rule_ver]
        summary = await lot_svc.get_summary(user_id=ctx.user_id, portfolio_id=ctx.portfolio_id)
        disposals, _ = await lot_svc.list_disposals(
            user_id=ctx.user_id, portfolio_id=ctx.portfolio_id
        )
        lots, _ = await lot_svc.list_tax_lots(
            user_id=ctx.user_id, portfolio_id=ctx.portfolio_id, include_closed=False
        )
        unrealized_ages = [
            {
                "lot_id": str(lot.id),
                "instrument_id": str(lot.instrument_id),
                "acquisition_date": lot.acquired_date.isoformat(),
                "evaluation_date": eval_date.isoformat(),
                "unrealized_age_days": (eval_date - lot.acquired_date).days,
                "note": "Unrealized age estimate as of evaluation_date; not a realized capital-gains classification.",
            }
            for lot in lots
        ]
        realized_classifications = [
            {
                "disposal_id": str(d.id),
                "disposal_date": d.disposed_date.isoformat(),
                "holding_period_days": d.holding_days,
                "classification": d.term_classification,
                "realized_gain_inr": str(d.realized_gain_base),
            }
            for d in disposals
        ]
        return {
            "is_estimate": True,
            "tax_rule_version": rule_ver,
            "effective_from": eff_from.isoformat(),
            "effective_to": eff_to.isoformat(),
            "statutory_source": "Income-tax Act, 1961 (India) via RIAAN Phase A tax_rules",
            "evaluation_date": eval_date.isoformat(),
            "realized_stcg_inr": str(summary.stcg_realized_gain_base),
            "realized_ltcg_inr": str(summary.ltcg_realized_gain_base),
            "unrealized_age_estimates": unrealized_ages,
            "realized_disposals": realized_classifications,
        }

    async def _vda_194s_check(ctx: ToolExecutionContext, args: BaseModel) -> dict[str, Any]:
        assert isinstance(args, Vda194SAssessmentArgs)
        assert ctx.portfolio_id is not None
        fy_start, fy_end = _parse_indian_fy_window(args.financial_year)

        # Read owner-scoped persisted VDA transactions from PostgreSQL; never trust model inputs.
        reversed_targets = (
            select(Transaction.reverses_txn_id)
            .where(
                Transaction.user_id == ctx.user_id,
                Transaction.portfolio_id == ctx.portfolio_id,
                Transaction.reverses_txn_id.is_not(None),
            )
            .scalar_subquery()
        )
        rows = (
            await db.execute(
                select(Transaction, FinancialInstrument)
                .join(
                    TransactionEntry,
                    TransactionEntry.transaction_id == Transaction.id,
                )
                .join(
                    FinancialInstrument,
                    FinancialInstrument.id == TransactionEntry.instrument_id,
                )
                .join(
                    AssetCategory,
                    AssetCategory.id == FinancialInstrument.category_id,
                )
                .where(
                    Transaction.user_id == ctx.user_id,
                    Transaction.portfolio_id == ctx.portfolio_id,
                    Transaction.trade_date >= fy_start,
                    Transaction.trade_date <= fy_end,
                    Transaction.txn_type != "REVERSAL",
                    Transaction.id.not_in(reversed_targets),
                    AssetCategory.asset_group.in_(tuple(_VDA_ASSET_GROUPS)),
                )
                .distinct(Transaction.id)
            )
        ).all()

        import_rec_ids = [txn.import_record_id for txn, _inst in rows if txn.import_record_id is not None]
        import_ids = [txn.import_id for txn, _inst in rows if txn.import_id is not None]
        txn_id_strs = [str(txn.id) for txn, _inst in rows]

        import_rec_map: dict[Any, ImportRecord] = {}
        if import_rec_ids:
            ir_rows = (
                await db.execute(
                    select(ImportRecord).where(
                        ImportRecord.id.in_(import_rec_ids),
                        ImportRecord.user_id == ctx.user_id,
                        ImportRecord.portfolio_id == ctx.portfolio_id,
                        ImportRecord.status == "COMMITTED",
                    )
                )
            ).scalars().all()
            import_rec_map = {r.id: r for r in ir_rows}

        ext_imp_map: dict[Any, ExternalImport] = {}
        if import_ids:
            ei_rows = (
                await db.execute(
                    select(ExternalImport).where(
                        ExternalImport.id.in_(import_ids),
                        ExternalImport.user_id == ctx.user_id,
                        ExternalImport.portfolio_id == ctx.portfolio_id,
                    )
                )
            ).scalars().all()
            ext_imp_map = {e.id: e for e in ei_rows}

        # Verify audit hash-chain integrity before trusting any AuditEvent attestation
        chain_check = await verify_audit_chain(db)
        attest_map: dict[str, AuditEvent] = {}
        if chain_check.valid and txn_id_strs:
            ae_rows = (
                await db.execute(
                    select(AuditEvent)
                    .where(
                        AuditEvent.event_type == "vda_legal_evidence_verified",
                        AuditEvent.resource_type == "transaction",
                        AuditEvent.resource_id.in_(txn_id_strs),
                    )
                    .order_by(AuditEvent.seq.asc())
                )
            ).scalars().all()
            for ae in ae_rows:
                # Reject self-attestations, unconfirmed authenticity, and unconfigured verifiers
                if ae.actor_id is None or ae.actor_id == ctx.user_id:
                    continue
                if ae.actor_id not in authorized_vda_verifiers:
                    continue
                if ae.action_metadata.get("document_authenticity_confirmed") is not True:
                    continue
                if ae.action_metadata.get("document_authenticity_method") not in {
                    "hmac_sha256_issuer_verified",
                    "authorized_human_review",
                }:
                    continue
                if not str(ae.action_metadata.get("reviewed_evidence_summary") or "").strip():
                    continue
                if ae.resource_id and ae.resource_id not in attest_map:
                    attest_map[ae.resource_id] = ae

        trusted_records: list[dict[str, Any]] = []
        for txn, _inst in rows:
            meta = dict(txn.metadata_json or {})
            ledger_gross_inr = Decimal(str(txn.gross_amount)) * Decimal(str(txn.fx_rate_to_base))
            ir = import_rec_map.get(txn.import_record_id) if txn.import_record_id else None
            ei = ext_imp_map.get(txn.import_id) if txn.import_id else None
            ae = attest_map.get(str(txn.id))
            valid_link = (
                ir is not None
                and ei is not None
                and ir.import_id == txn.import_id
                and ir.posted_txn_id == txn.id
                and isinstance(ir.normalized_json, dict)
            )
            verified_ev = dict(ir.normalized_json) if valid_link and ir is not None and ir.normalized_json else None
            verified_attestation: dict[str, Any] | None = None
            if (
                valid_link
                and ir is not None
                and ei is not None
                and ae is not None
                and ae.action_metadata.get("import_record_id") == str(ir.id)
                and ae.action_metadata.get("import_id") == str(ei.id)
                and ae.action_metadata.get("document_sha256") == ei.file_sha256
            ):
                verified_attestation = {
                    "attestation_event_id": str(ae.id),
                    "attestation_event_hash": ae.event_hash,
                    "verifier_actor_type": ae.actor_type,
                    "verifier_actor_id": str(ae.actor_id),
                    "document_sha256": ei.file_sha256,
                    "verified_facts_sha256": ae.action_metadata.get("verified_facts_sha256"),
                }

            trusted_records.append(
                {
                    "transaction_id": str(txn.id),
                    "trade_date": txn.trade_date,
                    "source_type": txn.source_type,
                    "import_id": txn.import_id,
                    "supporting_evidence_ref": str(ae.id) if verified_attestation is not None and ae is not None else None,
                    "ledger_gross_inr": str(ledger_gross_inr),
                    "verified_evidence": verified_ev,
                    "verified_attestation": verified_attestation,
                    "tds_deducted_inr": meta.get("tds_deducted_inr"),
                    "tds_deposited_confirmed": meta.get("tds_deposited_confirmed"),
                }
            )

        return evaluate_vda_194s_aggregation(
            financial_year=args.financial_year,
            records=trusted_records,
        )

    async def _market_regime(ctx: ToolExecutionContext, args: BaseModel) -> dict[str, Any]:
        assert isinstance(args, MarketRegimeArgs)
        from uuid import UUID

        inst_uuid = UUID(args.instrument_id)
        rows = await mkt_svc.list_price_history(
            instrument_id=inst_uuid, is_adjusted=False, limit=args.lookback_days
        )
        if len(rows) < 2:
            return {
                "instrument_id": args.instrument_id,
                "price_points": len(rows),
                "max_drawdown_pct": "0",
                "limitations": ["Insufficient price history to compute drawdown."],
            }
        ordered = sorted(rows, key=lambda r: r.price_date)
        peak = Decimal(str(ordered[0].close_price))
        max_dd = Decimal("0")
        for r in ordered:
            px = Decimal(str(r.close_price))
            if px > peak:
                peak = px
            if peak > Decimal("0"):
                dd = ((px - peak) / peak) * Decimal("100")
                if dd < max_dd:
                    max_dd = dd
        return {
            "instrument_id": args.instrument_id,
            "price_points": len(ordered),
            "evaluation_period": f"{ordered[0].price_date.isoformat()}..{ordered[-1].price_date.isoformat()}",
            "max_drawdown_pct": str(max_dd.quantize(Decimal("0.01"))),
        }

    for td in (
        ToolDefinition(
            name="dag_portfolio_breakdown",
            description="Deterministic portfolio weights, HHI, and >15% equity concentration flags.",
            read_only=True,
            required_scope="portfolio",
            args_schema=PortfolioBreakdownArgs,
            handler=_portfolio_breakdown,
            source_type="dag_capability",
        ),
        ToolDefinition(
            name="dag_tax_aging_and_harvesting",
            description="Deterministic effective-date tax lot aging & realized classification estimates.",
            read_only=True,
            required_scope="portfolio",
            args_schema=TaxAgingAndHarvestingArgs,
            handler=_tax_aging_and_harvesting,
            source_type="dag_capability",
        ),
        ToolDefinition(
            name="dag_vda_194s_assessment",
            description="Server-derived Section 194S tri-state classification & FY aggregation.",
            read_only=True,
            required_scope="portfolio",
            args_schema=Vda194SAssessmentArgs,
            handler=_vda_194s_check,
            source_type="dag_capability",
        ),
        ToolDefinition(
            name="dag_market_regime",
            description="Deterministic trailing price drawdown calculation.",
            read_only=True,
            required_scope="market_data",
            args_schema=MarketRegimeArgs,
            handler=_market_regime,
            source_type="dag_capability",
        ),
    ):
        registry.register(td)
    return registry
