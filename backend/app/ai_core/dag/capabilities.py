"""Deterministic read-only financial capabilities & server-derived Section 194S classifier (Stage C1)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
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
from app.ai_core.tools.registry import ToolDefinition, ToolExecutionContext, ToolRegistry
from app.db.models.accounting import FinancialInstrument

CLASSIFIER_194S_VERSION = "in_194s_classifier_v1"
EQUITY_CONCENTRATION_THRESHOLD_PCT = Decimal("15")


class PortfolioBreakdownArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include_zero: bool = False


class TaxAgingAndHarvestingArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evaluation_date: date | None = None
    tax_rule_version: str = Field(default="in_2025_v1", min_length=1, max_length=32)


class Vda194SAssessmentArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    financial_year: str = Field(default="FY 2025-26", min_length=4, max_length=16)
    records: list[dict[str, Any]] = Field(default_factory=list, max_length=100)


class MarketRegimeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instrument_id: str
    lookback_days: int = Field(default=90, ge=5, le=365)


def classify_vda_transfer_194s(
    record: dict[str, Any],
) -> tuple[Literal["qualifying_transfer_for_consideration", "non_qualifying_transfer", "indeterminate"], str]:
    """Server-derived tri-state Section 194S classification; never trusts model-supplied booleans."""
    txn_type = str(record.get("txn_type") or "").strip().lower()
    beneficial_changed = record.get("beneficial_ownership_changed")
    transferor = str(record.get("transferor") or "").strip()
    transferee = str(record.get("transferee") or "").strip()
    legal_payer = str(record.get("legal_payer") or "").strip()
    legal_payee = str(record.get("legal_payee") or "").strip()
    payer_class = str(record.get("payer_classification") or "").strip().lower()
    payee_residency = str(record.get("payee_residency") or "").strip().lower()
    raw_consideration = record.get("consideration_paid_or_payable_inr")

    # Explicit non-qualifying evidence: internal self-custody move with zero beneficial-ownership change
    if txn_type in {"self_custody_transfer", "wallet_transfer"} and beneficial_changed is False:
        return (
            "non_qualifying_transfer",
            "Verified internal/self-custody movement with beneficial_ownership_changed=False.",
        )

    # Exchange withdrawals without verified beneficial-ownership/counterparty evidence stay indeterminate
    if txn_type in {"exchange_withdrawal", "withdrawal"} and beneficial_changed is not True:
        return (
            "indeterminate",
            "Exchange withdrawal lacks verified beneficial-ownership transfer and counterparty evidence.",
        )

    # Qualifying transfer requires complete legal-party, residency, classification, & consideration evidence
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
            if cons_dec > Decimal("0"):
                return (
                    "qualifying_transfer_for_consideration",
                    "Verified transfer of beneficial ownership for positive consideration with complete legal-party provenance.",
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
    indeterminate_count = 0
    deducted_total = Decimal("0")
    has_deducted = False
    deposited_all: bool | None = None

    for rec in records:
        cls_status, reason = classify_vda_transfer_194s(rec)
        if cls_status == "non_qualifying_transfer":
            continue
        if cls_status == "indeterminate":
            indeterminate_count += 1
            limitations.append(reason)
            continue

        key = (
            str(rec["legal_payer"]).strip(),
            str(rec["legal_payee"]).strip(),
            str(rec["payee_residency"]).strip().lower(),
            financial_year,
            str(rec["payer_classification"]).strip().lower(),
        )
        cons = Decimal(str(rec["consideration_paid_or_payable_inr"]))
        buckets[key] = buckets.get(key, Decimal("0")) + cons
        if rec.get("tds_deducted_inr") is not None:
            deducted_total += Decimal(str(rec["tds_deducted_inr"]))
            has_deducted = True
        if rec.get("tds_deposited_confirmed") is not None:
            val_dep = bool(rec["tds_deposited_confirmed"])
            deposited_all = val_dep if deposited_all is None else (deposited_all and val_dep)

    if indeterminate_count > 0 or not buckets:
        return {
            "financial_year": financial_year,
            "classifier_rule_version": CLASSIFIER_194S_VERSION,
            "tds_applicable": None,
            "tds_deducted_inr": str(deducted_total) if has_deducted else None,
            "tds_deposited_confirmed": deposited_all,
            "qualifying_consideration_inr": str(sum(buckets.values(), Decimal("0"))),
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
        "aggregations": agg_out,
        "limitations": [],
    }


def build_dag_read_only_tool_registry(db: AsyncSession) -> ToolRegistry:
    """Build ToolRegistry with Phase A base tools + Stage C1 deterministic capabilities."""
    from app.ai_core.tools.read_only_tools import build_default_read_only_tool_registry

    registry = build_default_read_only_tool_registry(db)
    proj_svc = ProjectionQueryService(db)
    lot_svc = TaxLotQueryService(db)
    mkt_svc = MarketDataQueryService(db)

    async def _portfolio_breakdown(ctx: ToolExecutionContext, args: BaseModel) -> dict[str, Any]:
        assert isinstance(args, PortfolioBreakdownArgs)
        assert ctx.portfolio_id is not None
        positions = await proj_svc.list_current_positions(
            user_id=ctx.user_id, portfolio_id=ctx.portfolio_id, include_zero=args.include_zero
        )
        val = await proj_svc.get_latest_valuation(user_id=ctx.user_id, portfolio_id=ctx.portfolio_id)
        total_mv = Decimal(str(val.total_market_value)) if val is not None else Decimal("0")
        inst_ids = [p.instrument_id for p in positions]
        inst_map: dict[Any, FinancialInstrument] = {}
        if inst_ids:
            rows = (
                await db.execute(
                    select(FinancialInstrument).where(FinancialInstrument.id.in_(inst_ids))
                )
            ).scalars().all()
            inst_map = {r.id: r for r in rows}

        items: list[dict[str, Any]] = []
        hhi = Decimal("0")
        concentration_flags: list[dict[str, Any]] = []
        for p in positions:
            inst = inst_map.get(p.instrument_id)
            qty = Decimal(str(p.quantity))
            avg_cost = Decimal(str(p.avg_cost_per_unit)) if p.avg_cost_per_unit is not None else Decimal("0")
            est_val = qty * avg_cost
            weight_pct = (
                (est_val / total_mv * Decimal("100")).quantize(Decimal("0.01"))
                if total_mv > Decimal("0")
                else Decimal("0")
            )
            w_frac = weight_pct / Decimal("100")
            hhi += w_frac * w_frac
            if weight_pct > EQUITY_CONCENTRATION_THRESHOLD_PCT:
                concentration_flags.append(
                    {
                        "instrument_id": str(p.instrument_id),
                        "symbol": inst.symbol if inst else None,
                        "weight_pct": str(weight_pct),
                        "threshold_pct": str(EQUITY_CONCENTRATION_THRESHOLD_PCT),
                    }
                )
            items.append(
                {
                    "instrument_id": str(p.instrument_id),
                    "symbol": inst.symbol if inst else None,
                    "isin": inst.isin if inst else None,
                    "asset_class": inst.asset_class if inst else "unknown",
                    "currency": p.cost_currency,
                    "quantity": str(qty),
                    "weight_pct": str(weight_pct),
                }
            )
        return {
            "holdings_count": len(positions),
            "total_market_value_inr": str(total_mv),
            "hhi_concentration": str(hhi.quantize(Decimal("0.0001"))),
            "equity_concentration_threshold_pct": str(EQUITY_CONCENTRATION_THRESHOLD_PCT),
            "concentration_flags": concentration_flags,
            "positions": items,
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
        return evaluate_vda_194s_aggregation(
            financial_year=args.financial_year,
            records=args.records,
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
