"""5 starter read-only financial tools wrapping Phase A read-only query services (Stage B3)."""

from __future__ import annotations

from datetime import date
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.services.query_service import (
    MarketDataQueryService,
    ProjectionQueryService,
)
from app.accounting.services.tax_lot_query_service import TaxLotQueryService
from app.ai_core.tools.registry import ToolDefinition, ToolExecutionContext, ToolRegistry


class GetPortfolioHoldingsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include_zero: bool = False


class GetLatestValuationArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GetTaxLotsSummaryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_date: date | None = None
    to_date: date | None = None


class GetPriceHistoryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instrument_id: UUID
    is_adjusted: bool = False
    start_date: date | None = None
    end_date: date | None = None
    limit: int = Field(default=30, ge=1, le=200)


class GetFxRateArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_currency: str = Field(min_length=2, max_length=10)
    quote_currency: str = Field(min_length=2, max_length=10)


def build_default_read_only_tool_registry(db: AsyncSession) -> ToolRegistry:
    """Build ToolRegistry populated exclusively with read-only Phase A query wrappers."""
    registry = ToolRegistry()
    proj_svc = ProjectionQueryService(db)
    lot_svc = TaxLotQueryService(db)
    mkt_svc = MarketDataQueryService(db)

    async def _get_portfolio_holdings(
        ctx: ToolExecutionContext, args: BaseModel
    ) -> dict[str, Any]:
        assert isinstance(args, GetPortfolioHoldingsArgs)
        assert ctx.portfolio_id is not None
        rows = await proj_svc.list_current_positions(
            user_id=ctx.user_id,
            portfolio_id=ctx.portfolio_id,
            include_zero=args.include_zero,
        )
        return {"holdings": [r.model_dump(mode="json") for r in rows], "count": len(rows)}

    async def _get_latest_valuation(
        ctx: ToolExecutionContext, args: BaseModel
    ) -> dict[str, Any]:
        assert isinstance(args, GetLatestValuationArgs)
        assert ctx.portfolio_id is not None
        val = await proj_svc.get_latest_valuation(
            user_id=ctx.user_id, portfolio_id=ctx.portfolio_id
        )
        return {"valuation": val.model_dump(mode="json") if val is not None else None}

    async def _get_tax_lots_summary(
        ctx: ToolExecutionContext, args: BaseModel
    ) -> dict[str, Any]:
        assert isinstance(args, GetTaxLotsSummaryArgs)
        assert ctx.portfolio_id is not None
        summary = await lot_svc.get_summary(
            user_id=ctx.user_id,
            portfolio_id=ctx.portfolio_id,
            from_date=args.from_date,
            to_date=args.to_date,
        )
        return {"tax_lot_summary": summary.model_dump(mode="json")}

    async def _get_price_history(
        ctx: ToolExecutionContext, args: BaseModel
    ) -> dict[str, Any]:
        assert isinstance(args, GetPriceHistoryArgs)
        rows = await mkt_svc.list_price_history(
            instrument_id=args.instrument_id,
            is_adjusted=args.is_adjusted,
            start_date=args.start_date,
            end_date=args.end_date,
            limit=args.limit,
        )
        return {"prices": [r.model_dump(mode="json") for r in rows], "count": len(rows)}

    async def _get_fx_rate(ctx: ToolExecutionContext, args: BaseModel) -> dict[str, Any]:
        assert isinstance(args, GetFxRateArgs)
        rate = await mkt_svc.get_latest_fx_rate(
            base_currency=args.base_currency, quote_currency=args.quote_currency
        )
        return {"fx_rate": rate.model_dump(mode="json") if rate is not None else None}

    for tool_def in (
        ToolDefinition(
            name="get_portfolio_holdings",
            description="Read current portfolio holdings/positions from PostgreSQL.",
            read_only=True,
            required_scope="portfolio",
            args_schema=GetPortfolioHoldingsArgs,
            handler=_get_portfolio_holdings,
            source_type="positions",
        ),
        ToolDefinition(
            name="get_latest_valuation",
            description="Read latest persisted portfolio valuation snapshot from PostgreSQL.",
            read_only=True,
            required_scope="portfolio",
            args_schema=GetLatestValuationArgs,
            handler=_get_latest_valuation,
            source_type="valuation",
        ),
        ToolDefinition(
            name="get_tax_lots_summary",
            description="Read FIFO tax-lot & estimated Indian capital-gains summary.",
            read_only=True,
            required_scope="portfolio",
            args_schema=GetTaxLotsSummaryArgs,
            handler=_get_tax_lots_summary,
            source_type="tax_lots",
        ),
        ToolDefinition(
            name="get_price_history",
            description="Read historical market prices for an instrument from PostgreSQL.",
            read_only=True,
            required_scope="market_data",
            args_schema=GetPriceHistoryArgs,
            handler=_get_price_history,
            source_type="market_data",
        ),
        ToolDefinition(
            name="get_fx_rate",
            description="Read latest FX exchange rate from PostgreSQL.",
            read_only=True,
            required_scope="market_data",
            args_schema=GetFxRateArgs,
            handler=_get_fx_rate,
            source_type="fx_rate",
        ),
    ):
        registry.register(tool_def)

    return registry
