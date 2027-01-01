"""Read-model query service for FIFO Tax Lots, Disposals, and Capital Gains Summary."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.errors import InvalidFinancialValueError
from app.accounting.repositories.containers import PortfolioRepository
from app.accounting.repositories.tax_lots import TaxLotReadRepository
from app.accounting.schemas.tax_lots import (
    TaxLotDisposalOutput,
    TaxLotOutput,
    TaxLotRebuildRunOutput,
    TaxLotSummaryOutput,
)
from app.accounting.services.tax_lot_service import TAX_DISCLAIMER
from app.core.exceptions import NotFoundError
from app.db.models.accounting import TaxLot, TaxLotDisposal, TaxLotRebuildRun

_FIAT_QUANT = Decimal("0.000001")
_ZERO_FIAT = Decimal("0.000000")


def _validate_date_range(*, from_date: date | None, to_date: date | None) -> None:
    if from_date is not None and to_date is not None and from_date > to_date:
        raise InvalidFinancialValueError("from_date must not be after to_date.")


def _parse_notes(notes: str | None) -> dict[str, Any]:
    if not notes:
        return {}
    try:
        parsed = json.loads(notes)
        return parsed if isinstance(parsed, dict) else {"raw_notes": notes}
    except ValueError:
        return {"raw_notes": notes}


def _to_tax_lot_output(row: TaxLot) -> TaxLotOutput:
    return TaxLotOutput(
        id=row.id,
        portfolio_id=row.portfolio_id,
        account_id=row.account_id,
        folio_key=row.folio_key,
        instrument_id=row.instrument_id,
        opening_txn_id=row.opening_txn_id,
        source_ca_app_id=row.source_ca_app_id,
        rebuild_run_id=row.rebuild_run_id,
        lot_origin=row.lot_origin,
        acquired_date=row.acquired_date,
        holding_period_start_date=row.holding_period_start_date,
        original_qty=str(row.original_qty),
        remaining_qty=str(row.remaining_qty),
        unit_cost_native=str(row.unit_cost_native),
        unit_cost_base=str(row.unit_cost_base),
        fmv_2018_01_31_base=(
            str(row.fmv_2018_01_31_base) if row.fmv_2018_01_31_base is not None else None
        ),
        sec_112a_eligible=row.sec_112a_eligible,
        sec_112a_provenance=row.sec_112a_provenance,
        tax_rule_version=row.tax_rule_version,
        jurisdiction=row.jurisdiction,
        is_closed=row.is_closed,
        computed_at=row.computed_at,
    )


def _to_disposal_output(row: TaxLotDisposal) -> TaxLotDisposalOutput:
    return TaxLotDisposalOutput(
        id=row.id,
        portfolio_id=row.portfolio_id,
        tax_lot_id=row.tax_lot_id,
        disposal_txn_id=row.disposal_txn_id,
        source_ca_app_id=row.source_ca_app_id,
        rebuild_run_id=row.rebuild_run_id,
        disposed_date=row.disposed_date,
        disposed_qty=str(row.disposed_qty),
        proceeds_base=str(row.proceeds_base),
        cost_basis_base=str(row.cost_basis_base),
        realized_gain_base=str(row.realized_gain_base),
        holding_days=row.holding_days,
        term_classification=row.term_classification,
        tax_rule_version=row.tax_rule_version,
        jurisdiction=row.jurisdiction,
        grandfathering_applied=row.grandfathering_applied,
        computed_at=row.computed_at,
    )


def _to_run_output(row: TaxLotRebuildRun) -> TaxLotRebuildRunOutput:
    return TaxLotRebuildRunOutput(
        id=row.id,
        portfolio_id=row.portfolio_id,
        tax_rule_version=row.tax_rule_version,
        jurisdiction=row.jurisdiction,
        trigger_reason=row.trigger_reason,
        status=row.status,
        lot_count=row.lot_count,
        disposal_count=row.disposal_count,
        computed_at=row.computed_at,
        notes_metadata=_parse_notes(row.notes),
    )


class TaxLotQueryService:
    """Ownership-enforced read queries over FIFO tax-lot projections."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._port_repo = PortfolioRepository(db)
        self._repo = TaxLotReadRepository(db)

    async def _require_portfolio(self, *, user_id: UUID, portfolio_id: UUID) -> None:
        port = await self._port_repo.get_by_id(user_id=user_id, portfolio_id=portfolio_id)
        if port is None:
            raise NotFoundError("Portfolio not found.")

    async def _resolve_run(
        self, *, user_id: UUID, portfolio_id: UUID, rebuild_run_id: UUID | None
    ) -> TaxLotRebuildRun | None:
        if rebuild_run_id is not None:
            run = await self._repo.get_rebuild_run(
                user_id=user_id, portfolio_id=portfolio_id, rebuild_run_id=rebuild_run_id
            )
            if run is None:
                raise NotFoundError("Tax lot rebuild run not found.")
            return run
        return await self._repo.get_latest_completed_run(
            user_id=user_id, portfolio_id=portfolio_id
        )

    async def list_rebuild_runs(
        self, *, user_id: UUID, portfolio_id: UUID, limit: int, offset: int
    ) -> tuple[list[TaxLotRebuildRunOutput], int]:
        await self._require_portfolio(user_id=user_id, portfolio_id=portfolio_id)
        rows, total = await self._repo.list_rebuild_runs(
            user_id=user_id, portfolio_id=portfolio_id, limit=limit, offset=offset
        )
        return [_to_run_output(r) for r in rows], total

    async def list_tax_lots(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID | None = None,
        instrument_id: UUID | None = None,
        include_closed: bool = False,
        rebuild_run_id: UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[TaxLotOutput], int]:
        await self._require_portfolio(user_id=user_id, portfolio_id=portfolio_id)
        run = await self._resolve_run(
            user_id=user_id, portfolio_id=portfolio_id, rebuild_run_id=rebuild_run_id
        )
        if run is None:
            return [], 0
        rows, total = await self._repo.list_tax_lots(
            user_id=user_id,
            portfolio_id=portfolio_id,
            rebuild_run_id=run.id,
            account_id=account_id,
            instrument_id=instrument_id,
            include_closed=include_closed,
            limit=limit,
            offset=offset,
        )
        return [_to_tax_lot_output(r) for r in rows], total

    async def list_disposals(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        instrument_id: UUID | None = None,
        term_classification: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        rebuild_run_id: UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[TaxLotDisposalOutput], int]:
        _validate_date_range(from_date=from_date, to_date=to_date)
        await self._require_portfolio(user_id=user_id, portfolio_id=portfolio_id)
        run = await self._resolve_run(
            user_id=user_id, portfolio_id=portfolio_id, rebuild_run_id=rebuild_run_id
        )
        if run is None:
            return [], 0
        rows, total = await self._repo.list_disposals(
            user_id=user_id,
            portfolio_id=portfolio_id,
            rebuild_run_id=run.id,
            instrument_id=instrument_id,
            term_classification=term_classification,
            from_date=from_date,
            to_date=to_date,
            limit=limit,
            offset=offset,
        )
        return [_to_disposal_output(r) for r in rows], total

    async def get_summary(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        from_date: date | None = None,
        to_date: date | None = None,
        rebuild_run_id: UUID | None = None,
    ) -> TaxLotSummaryOutput:
        _validate_date_range(from_date=from_date, to_date=to_date)
        await self._require_portfolio(user_id=user_id, portfolio_id=portfolio_id)
        run = await self._resolve_run(
            user_id=user_id, portfolio_id=portfolio_id, rebuild_run_id=rebuild_run_id
        )
        if run is None:
            return TaxLotSummaryOutput(
                rebuild_run_id=None,
                portfolio_id=portfolio_id,
                tax_rule_version=None,
                computed_at=None,
                stcg_realized_gain_base=str(_ZERO_FIAT),
                ltcg_realized_gain_base=str(_ZERO_FIAT),
                vda_realized_gain_base=str(_ZERO_FIAT),
                unknown_realized_gain_base=str(_ZERO_FIAT),
                total_realized_gain_base=str(_ZERO_FIAT),
                total_proceeds_base=str(_ZERO_FIAT),
                total_cost_basis_base=str(_ZERO_FIAT),
                disposal_count=0,
                open_lot_count=0,
                open_cost_basis_base=str(_ZERO_FIAT),
                sec_112a_grandfathered_count=0,
                ca_review_flags=[],
                disclaimer=TAX_DISCLAIMER,
            )

        disposals = await self._repo.list_all_disposals_for_summary(
            user_id=user_id,
            portfolio_id=portfolio_id,
            rebuild_run_id=run.id,
            from_date=from_date,
            to_date=to_date,
        )
        open_lots = await self._repo.list_open_lots_for_summary(
            user_id=user_id, portfolio_id=portfolio_id, rebuild_run_id=run.id
        )

        stcg = Decimal("0")
        ltcg = Decimal("0")
        vda = Decimal("0")
        unknown = Decimal("0")
        proceeds = Decimal("0")
        cost_basis = Decimal("0")
        gf_count = 0

        for d in disposals:
            gain = Decimal(d.realized_gain_base)
            proceeds += Decimal(d.proceeds_base)
            cost_basis += Decimal(d.cost_basis_base)
            if d.grandfathering_applied:
                gf_count += 1
            if d.term_classification == "STCG":
                stcg += gain
            elif d.term_classification == "LTCG":
                ltcg += gain
            elif d.term_classification == "VDA_FLAT":
                vda += gain
            else:
                unknown += gain

        total_gain = stcg + ltcg + vda + unknown
        open_cost = sum(
            (Decimal(lot.remaining_qty) * Decimal(lot.unit_cost_base) for lot in open_lots),
            Decimal("0"),
        )
        notes_meta = _parse_notes(run.notes)
        ca_flags = notes_meta.get("ca_review_flags")
        if not isinstance(ca_flags, list):
            ca_flags = []

        return TaxLotSummaryOutput(
            rebuild_run_id=run.id,
            portfolio_id=portfolio_id,
            tax_rule_version=run.tax_rule_version,
            computed_at=run.computed_at,
            stcg_realized_gain_base=str(stcg.quantize(_FIAT_QUANT)),
            ltcg_realized_gain_base=str(ltcg.quantize(_FIAT_QUANT)),
            vda_realized_gain_base=str(vda.quantize(_FIAT_QUANT)),
            unknown_realized_gain_base=str(unknown.quantize(_FIAT_QUANT)),
            total_realized_gain_base=str(total_gain.quantize(_FIAT_QUANT)),
            total_proceeds_base=str(proceeds.quantize(_FIAT_QUANT)),
            total_cost_basis_base=str(cost_basis.quantize(_FIAT_QUANT)),
            disposal_count=len(disposals),
            open_lot_count=len(open_lots),
            open_cost_basis_base=str(open_cost.quantize(_FIAT_QUANT)),
            sec_112a_grandfathered_count=gf_count,
            ca_review_flags=ca_flags,
            disclaimer=TAX_DISCLAIMER,
        )
