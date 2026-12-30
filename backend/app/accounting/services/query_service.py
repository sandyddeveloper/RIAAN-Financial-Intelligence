"""Deterministic read/query and transaction-preview services for the API layer."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.decimal_ctx import (
    FIAT_QUANT,
    PRICE_QUANT,
    QTY_QUANT,
    RATE_QUANT,
    RETURN_QUANT,
    format_exact_decimal,
)
from app.accounting.repositories.containers import (
    AccountRepository,
    InstrumentRepository,
    PortfolioRepository,
)
from app.accounting.repositories.ledger import TransactionRepository
from app.accounting.repositories.market_data import MarketDataRepository
from app.accounting.repositories.projections import (
    CashBalanceRepository,
    PositionSnapshotRepository,
)
from app.accounting.repositories.reads import (
    IngestionReadRepository,
    ValuationReadRepository,
)
from app.accounting.schemas.market_data import FxRateOutput, PriceHistoryOutput
from app.accounting.schemas.projections import (
    CashBalanceOutput,
    ExternalImportOutput,
    PortfolioValuationOutput,
    PositionSnapshotOutput,
    ReconciliationRecordOutput,
    ValuationAttributionOutput,
    ValuedHoldingOutput,
)
from app.accounting.schemas.transactions import (
    PostTransactionRequest,
    PreviewLegOutput,
    TransactionDetailOutput,
    TransactionEntryOutput,
    TransactionFeeOutput,
    TransactionOutput,
    TransactionPreviewOutput,
)
from app.accounting.services.commands import FeeInput, JournalLegInput, PostTransactionCommand
from app.accounting.services.market_data_service import _to_fx_output, _to_price_output
from app.accounting.services.validation import (
    derive_scoped_dedup_hash,
    validate_post_command,
)
from app.accounting.services.valuation_calc import PortfolioValuationResult, ValuedHolding
from app.accounting.types import (
    ReconciliationScope,
    validate_fx_currency_code,
    validate_iso_currency,
)
from app.core.exceptions import NotFoundError
from app.db.models.accounting import (
    CashBalance,
    PortfolioValuation,
    PositionSnapshot,
    Transaction,
    TransactionEntry,
    TransactionFee,
)
from app.db.models.connections import DataProvider


def _fmt_fiat(v) -> str:
    return format_exact_decimal(v, FIAT_QUANT)


def _fmt_qty(v) -> str:
    return format_exact_decimal(v, QTY_QUANT)


def _fmt_price(v) -> str:
    return format_exact_decimal(v, PRICE_QUANT)


def _fmt_rate(v) -> str:
    return format_exact_decimal(v, RATE_QUANT)


def _fmt_ret(v) -> str:
    return format_exact_decimal(v, RETURN_QUANT)


def to_transaction_output(
    txn: Transaction, *, idempotent_replay: bool = False
) -> TransactionOutput:
    return TransactionOutput(
        id=txn.id,
        portfolio_id=txn.portfolio_id,
        account_id=txn.account_id,
        txn_type=txn.txn_type,
        txn_subtype=txn.txn_subtype,
        status=txn.status,
        trade_date=txn.trade_date,
        settlement_date=txn.settlement_date,
        settlement_status=txn.settlement_status,
        effective_at=txn.effective_at,
        sequence_no=txn.sequence_no,
        currency=txn.currency,
        fx_rate_to_base=_fmt_rate(txn.fx_rate_to_base),
        base_currency=txn.base_currency,
        gross_amount=_fmt_fiat(txn.gross_amount),
        total_fees=_fmt_fiat(txn.total_fees),
        total_taxes=_fmt_fiat(txn.total_taxes),
        total_fees_base=_fmt_fiat(txn.total_fees_base),
        total_taxes_base=_fmt_fiat(txn.total_taxes_base),
        net_amount=_fmt_fiat(txn.net_amount),
        is_external_cash_flow=txn.is_external_cash_flow,
        source_type=txn.source_type,
        external_ref_id=txn.external_ref_id,
        correlation_id=txn.correlation_id,
        reverses_txn_id=txn.reverses_txn_id,
        is_reversal=txn.is_reversal,
        dedup_hash=txn.dedup_hash,
        notes=txn.notes,
        created_at=txn.created_at,
        idempotent_replay=idempotent_replay,
    )


def _to_entry_output(e: TransactionEntry) -> TransactionEntryOutput:
    return TransactionEntryOutput(
        id=e.id,
        line_no=e.line_no,
        entry_account_type=e.entry_account_type,
        instrument_id=e.instrument_id,
        direction=e.direction,
        quantity=_fmt_qty(e.quantity),
        unit_price=_fmt_price(e.unit_price) if e.unit_price is not None else None,
        amount=_fmt_fiat(e.amount),
        capitalized_fee_amount=_fmt_fiat(e.capitalized_fee_amount),
        capitalized_fee_base_amount=_fmt_fiat(e.capitalized_fee_base_amount),
        currency=e.currency,
        fx_rate_to_base=_fmt_rate(e.fx_rate_to_base),
        base_amount=_fmt_fiat(e.base_amount),
        base_currency=e.base_currency,
        memo=e.memo,
    )


def _to_fee_output(f: TransactionFee) -> TransactionFeeOutput:
    return TransactionFeeOutput(
        id=f.id,
        journal_entry_id=f.journal_entry_id,
        reverses_fee_id=f.reverses_fee_id,
        fee_type=f.fee_type,
        is_tax=f.is_tax,
        capitalized_in_cost=f.capitalized_in_cost,
        amount=_fmt_fiat(f.amount),
        currency=f.currency,
        fx_rate_to_base=_fmt_rate(f.fx_rate_to_base),
        base_amount=_fmt_fiat(f.base_amount),
        base_currency=f.base_currency,
        fee_instrument_id=f.fee_instrument_id,
        fee_instrument_qty=_fmt_qty(f.fee_instrument_qty) if f.fee_instrument_qty is not None else None,
        notes=f.notes,
    )


def _to_cash_output(c: CashBalance) -> CashBalanceOutput:
    return CashBalanceOutput(
        id=c.id,
        portfolio_id=c.portfolio_id,
        account_id=c.account_id,
        currency=c.currency,
        trade_date_balance=_fmt_fiat(c.trade_date_balance),
        settled_balance=_fmt_fiat(c.settled_balance),
        unsettled_receivable=_fmt_fiat(c.unsettled_receivable),
        unsettled_payable=_fmt_fiat(c.unsettled_payable),
        unsettled_balance=_fmt_fiat(c.unsettled_balance),
        unconfirmed_receivable=_fmt_fiat(c.unconfirmed_receivable),
        unconfirmed_payable=_fmt_fiat(c.unconfirmed_payable),
        unconfirmed_balance=_fmt_fiat(c.unconfirmed_balance),
        available_balance=_fmt_fiat(c.available_balance),
        negative_cash_status=c.negative_cash_status,
        as_of_date=c.as_of_date,
        last_txn_id=c.last_txn_id,
        recomputed_at=c.recomputed_at,
    )


def _to_position_output(p: PositionSnapshot) -> PositionSnapshotOutput:
    return PositionSnapshotOutput(
        id=p.id,
        portfolio_id=p.portfolio_id,
        account_id=p.account_id,
        instrument_id=p.instrument_id,
        as_of_date=p.as_of_date,
        is_latest=p.is_latest,
        quantity=_fmt_qty(p.quantity),
        avg_cost_native=_fmt_price(p.avg_cost_native),
        avg_cost_base=_fmt_price(p.avg_cost_base),
        cost_basis_native=_fmt_fiat(p.cost_basis_native),
        cost_basis_base=_fmt_fiat(p.cost_basis_base),
        native_currency=p.native_currency,
        base_currency=p.base_currency,
        market_price_native=_fmt_price(p.market_price_native) if p.market_price_native is not None else None,
        market_value_native=_fmt_fiat(p.market_value_native) if p.market_value_native is not None else None,
        market_value_base=_fmt_fiat(p.market_value_base) if p.market_value_base is not None else None,
        unrealized_pnl_native=_fmt_fiat(p.unrealized_pnl_native) if p.unrealized_pnl_native is not None else None,
        unrealized_pnl_base=_fmt_fiat(p.unrealized_pnl_base) if p.unrealized_pnl_base is not None else None,
        unrealized_fx_pnl_base=_fmt_fiat(p.unrealized_fx_pnl_base) if p.unrealized_fx_pnl_base is not None else None,
        realized_pnl_cum_base=_fmt_fiat(p.realized_pnl_cum_base),
        dividends_cum_base=_fmt_fiat(p.dividends_cum_base),
        freshness_status=p.freshness_status,
        valuation_status=p.valuation_status,
        recomputed_at=p.recomputed_at,
    )


def _to_valuation_output(v: PortfolioValuation) -> PortfolioValuationOutput:
    return PortfolioValuationOutput(
        id=v.id,
        portfolio_id=v.portfolio_id,
        valuation_date=v.valuation_date,
        base_currency=v.base_currency,
        total_market_value=_fmt_fiat(v.total_market_value) if v.total_market_value is not None else None,
        valued_market_value=_fmt_fiat(v.valued_market_value),
        cash_value=_fmt_fiat(v.cash_value),
        total_invested_net=_fmt_fiat(v.total_invested_net),
        total_cost_basis=_fmt_fiat(v.total_cost_basis),
        unrealized_pnl=_fmt_fiat(v.unrealized_pnl) if v.unrealized_pnl is not None else None,
        realized_pnl_cum=_fmt_fiat(v.realized_pnl_cum),
        dividends_cum=_fmt_fiat(v.dividends_cum),
        fees_cum=_fmt_fiat(v.fees_cum),
        taxes_cum=_fmt_fiat(v.taxes_cum),
        xirr=_fmt_ret(v.xirr) if v.xirr is not None else None,
        cagr=_fmt_ret(v.cagr) if v.cagr is not None else None,
        twr_cumulative=_fmt_ret(v.twr_cumulative) if v.twr_cumulative is not None else None,
        mwr_cumulative=_fmt_ret(v.mwr_cumulative) if v.mwr_cumulative is not None else None,
        completeness_status=v.completeness_status,
        missing_price_count=v.missing_price_count,
        stale_price_count=v.stale_price_count,
        missing_fx_count=v.missing_fx_count,
        stale_fx_count=v.stale_fx_count,
        warnings=list(v.warnings_json),
        computed_at=v.computed_at,
    )


def _to_valued_holding_output(h: ValuedHolding) -> ValuedHoldingOutput:
    return ValuedHoldingOutput(
        account_id=h.account_id,
        instrument_id=h.instrument_id,
        symbol=h.symbol,
        asset_group=h.asset_group,
        quantity=_fmt_qty(h.quantity),
        native_currency=h.native_currency,
        base_currency=h.base_currency,
        market_price_native=(
            _fmt_price(h.market_price_native) if h.market_price_native is not None else None
        ),
        price_source=h.price_source,
        price_type=h.price_type,
        price_date=h.price_date,
        price_timestamp=h.price_timestamp,
        is_adjusted=h.is_adjusted,
        price_freshness=h.price_freshness,
        fx_rate_used=_fmt_rate(h.fx_rate_used) if h.fx_rate_used is not None else None,
        fx_rate_type=h.fx_rate_type,
        fx_freshness=h.fx_freshness,
        market_value_native=(
            _fmt_fiat(h.market_value_native) if h.market_value_native is not None else None
        ),
        market_value_base=(
            _fmt_fiat(h.market_value_base) if h.market_value_base is not None else None
        ),
        cost_basis_base=_fmt_fiat(h.cost_basis_base),
        unrealized_pnl_base=(
            _fmt_fiat(h.unrealized_pnl_base) if h.unrealized_pnl_base is not None else None
        ),
        realized_pnl_cum_base=_fmt_fiat(h.realized_pnl_cum_base),
        valuation_status=h.valuation_status,
        warnings=[dict(w) for w in h.warnings],
    )


def to_valuation_attribution_output(
    result: PortfolioValuationResult, *, persisted: bool
) -> ValuationAttributionOutput:
    return ValuationAttributionOutput(
        valuation_date=result.valuation_date,
        base_currency=result.base_currency,
        total_market_value=(
            _fmt_fiat(result.total_market_value)
            if result.total_market_value is not None
            else None
        ),
        valued_market_value=_fmt_fiat(result.valued_market_value),
        cash_value=_fmt_fiat(result.cash_value),
        total_invested_net=_fmt_fiat(result.total_invested_net),
        total_cost_basis=_fmt_fiat(result.total_cost_basis),
        unrealized_pnl=(
            _fmt_fiat(result.unrealized_pnl) if result.unrealized_pnl is not None else None
        ),
        realized_pnl_cum=_fmt_fiat(result.realized_pnl_cum),
        dividends_cum=_fmt_fiat(result.dividends_cum),
        fees_cum=_fmt_fiat(result.fees_cum),
        taxes_cum=_fmt_fiat(result.taxes_cum),
        xirr=_fmt_ret(result.xirr) if result.xirr is not None else None,
        cagr=_fmt_ret(result.cagr) if result.cagr is not None else None,
        twr_cumulative=_fmt_ret(result.twr_cumulative) if result.twr_cumulative is not None else None,
        mwr_cumulative=_fmt_ret(result.mwr_cumulative) if result.mwr_cumulative is not None else None,
        completeness_status=result.completeness_status,
        missing_price_count=result.missing_price_count,
        stale_price_count=result.stale_price_count,
        missing_fx_count=result.missing_fx_count,
        stale_fx_count=result.stale_fx_count,
        allocation=dict(result.allocation_json),
        warnings=[dict(w) for w in result.warnings_json],
        holdings=[_to_valued_holding_output(h) for h in result.holdings],
        persisted=persisted,
    )


def build_post_command(
    *, user_id: UUID, portfolio_id: UUID, req: PostTransactionRequest
) -> PostTransactionCommand:
    return PostTransactionCommand(
        user_id=user_id,
        portfolio_id=portfolio_id,
        account_id=req.account_id,
        txn_type=req.txn_type,
        txn_subtype=req.txn_subtype,
        trade_date=req.trade_date,
        settlement_date=req.settlement_date,
        settlement_status=req.settlement_status,
        effective_at=req.effective_at,
        currency=req.currency,
        fx_rate_to_base=req.fx_rate_to_base,
        gross_amount=req.gross_amount,
        net_amount=req.net_amount,
        is_external_cash_flow=req.is_external_cash_flow,
        source_type=req.source_type,
        idempotency_key=req.idempotency_key,
        dedup_hash=req.dedup_hash,
        external_ref_id=req.external_ref_id,
        correlation_id=req.correlation_id,
        notes=req.notes,
        metadata_json=dict(req.metadata),
        legs=tuple(
            JournalLegInput(
                entry_account_type=leg.entry_account_type,
                direction=leg.direction,
                amount=leg.amount,
                currency=leg.currency,
                fx_rate_to_base=leg.fx_rate_to_base,
                base_amount=leg.base_amount,
                base_currency=leg.base_currency,
                instrument_id=leg.instrument_id,
                quantity=leg.quantity,
                unit_price=leg.unit_price,
                capitalized_fee_amount=leg.capitalized_fee_amount,
                capitalized_fee_base_amount=leg.capitalized_fee_base_amount,
                memo=leg.memo,
            )
            for leg in req.legs
        ),
        fees=tuple(
            FeeInput(
                fee_type=fee.fee_type,
                is_tax=fee.is_tax,
                capitalized_in_cost=fee.capitalized_in_cost,
                amount=fee.amount,
                currency=fee.currency,
                journal_entry_line_no=fee.journal_entry_line_no,
                fx_rate_to_base=fee.fx_rate_to_base,
                fee_instrument_id=fee.fee_instrument_id,
                fee_instrument_qty=fee.fee_instrument_qty,
                notes=fee.notes,
            )
            for fee in req.fees
        ),
    )


class TransactionQueryService:
    """Read-only transaction preview and ledger history service."""

    def __init__(self, db: AsyncSession) -> None:
        self._portfolio_repo = PortfolioRepository(db)
        self._account_repo = AccountRepository(db)
        self._instrument_repo = InstrumentRepository(db)
        self._txn_repo = TransactionRepository(db)

    async def preview_transaction(
        self, *, user_id: UUID, portfolio_id: UUID, req: PostTransactionRequest
    ) -> TransactionPreviewOutput:
        portfolio = await self._portfolio_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")

        account = await self._account_repo.get_by_id(
            user_id=user_id, account_id=req.account_id, portfolio_id=portfolio.id
        )
        if account is None:
            raise NotFoundError("Account not found in portfolio.")

        cmd = build_post_command(user_id=user_id, portfolio_id=portfolio.id, req=req)
        dedup_hash = derive_scoped_dedup_hash(
            user_id=user_id,
            portfolio_id=portfolio.id,
            account_id=account.id,
            idempotency_key=cmd.idempotency_key,
            explicit_dedup_hash=cmd.dedup_hash,
        )
        existing = await self._txn_repo.get_by_dedup_hash(
            user_id=user_id,
            portfolio_id=portfolio.id,
            account_id=account.id,
            dedup_hash=dedup_hash,
        )

        instrument_ids: set[UUID] = set()
        for leg in cmd.legs:
            if leg.instrument_id is not None:
                instrument_ids.add(leg.instrument_id)
        for fee in cmd.fees:
            if fee.fee_instrument_id is not None:
                instrument_ids.add(fee.fee_instrument_id)
        instruments = await self._instrument_repo.get_many_by_ids(instrument_ids=instrument_ids)

        validated = validate_post_command(
            cmd,
            portfolio_base_currency=portfolio.base_currency,
            instruments=instruments,
            dedup_hash=dedup_hash,
        )

        return TransactionPreviewOutput(
            valid=True,
            portfolio_id=portfolio.id,
            account_id=account.id,
            txn_type=validated.txn_type.value,
            currency=validated.currency,
            base_currency=validated.base_currency,
            gross_amount=_fmt_fiat(validated.gross_amount),
            total_fees=_fmt_fiat(validated.total_fees),
            total_taxes=_fmt_fiat(validated.total_taxes),
            total_fees_base=_fmt_fiat(validated.total_fees_base),
            total_taxes_base=_fmt_fiat(validated.total_taxes_base),
            net_amount=_fmt_fiat(validated.net_amount),
            dedup_hash=validated.dedup_hash,
            already_posted=existing is not None,
            existing_transaction_id=existing.id if existing is not None else None,
            legs=[
                PreviewLegOutput(
                    line_no=leg.line_no,
                    entry_account_type=leg.entry_account_type.value,
                    direction=leg.direction.value,
                    amount=_fmt_fiat(leg.amount),
                    currency=leg.currency,
                    fx_rate_to_base=_fmt_rate(leg.fx_rate_to_base),
                    base_amount=_fmt_fiat(leg.base_amount),
                    base_currency=leg.base_currency,
                    instrument_id=leg.instrument_id,
                    quantity=_fmt_qty(leg.quantity),
                )
                for leg in validated.legs
            ],
        )

    async def get_transaction(
        self, *, user_id: UUID, portfolio_id: UUID, transaction_id: UUID
    ) -> TransactionDetailOutput:
        portfolio = await self._portfolio_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")

        txn = await self._txn_repo.get_by_id(
            user_id=user_id, transaction_id=transaction_id, portfolio_id=portfolio.id
        )
        if txn is None:
            raise NotFoundError("Transaction not found in portfolio.")

        entries = await self._txn_repo.list_entries(transaction_id=txn.id)
        fees = await self._txn_repo.list_fees(transaction_id=txn.id)
        base = to_transaction_output(txn)
        return TransactionDetailOutput(
            **base.model_dump(),
            entries=[_to_entry_output(e) for e in entries],
            fees=[_to_fee_output(f) for f in fees],
        )

    async def list_transactions(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID | None = None,
        txn_type: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[TransactionOutput], int]:
        portfolio = await self._portfolio_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")

        if account_id is not None:
            acct = await self._account_repo.get_by_id(
                user_id=user_id, account_id=account_id, portfolio_id=portfolio.id
            )
            if acct is None:
                raise NotFoundError("Account not found in portfolio.")

        rows, total = await self._txn_repo.list_transactions(
            user_id=user_id,
            portfolio_id=portfolio.id,
            account_id=account_id,
            txn_type=txn_type,
            from_date=from_date,
            to_date=to_date,
            limit=limit,
            offset=offset,
        )
        return [to_transaction_output(r) for r in rows], total


def _fmt_recon_value(scope: str, value) -> str:
    if scope in (ReconciliationScope.COST_BASIS.value, ReconciliationScope.CASH_BALANCE.value):
        return _fmt_fiat(value)
    return _fmt_qty(value)


class ProjectionQueryService:
    """Ownership-scoped read service for cash, positions, valuations, imports, and reconciliation."""

    def __init__(self, db: AsyncSession) -> None:
        self._portfolio_repo = PortfolioRepository(db)
        self._account_repo = AccountRepository(db)
        self._cash_repo = CashBalanceRepository(db)
        self._pos_repo = PositionSnapshotRepository(db)
        self._val_repo = ValuationReadRepository(db)
        self._ing_repo = IngestionReadRepository(db)

    async def _assert_portfolio(
        self, *, user_id: UUID, portfolio_id: UUID, account_id: UUID | None = None
    ) -> None:
        portfolio = await self._portfolio_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")
        if account_id is not None:
            acct = await self._account_repo.get_by_id(
                user_id=user_id, account_id=account_id, portfolio_id=portfolio.id
            )
            if acct is None:
                raise NotFoundError("Account not found in portfolio.")

    async def list_cash_balances(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID | None = None,
        currency: str | None = None,
    ) -> list[CashBalanceOutput]:
        await self._assert_portfolio(
            user_id=user_id, portfolio_id=portfolio_id, account_id=account_id
        )
        ccy = (
            validate_iso_currency(currency, field_name="currency")
            if currency is not None
            else None
        )
        rows = await self._cash_repo.list_by_portfolio(
            user_id=user_id,
            portfolio_id=portfolio_id,
            account_id=account_id,
            currency=ccy,
        )
        return [_to_cash_output(r) for r in rows]

    async def list_current_positions(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID | None = None,
        include_zero: bool = False,
    ) -> list[PositionSnapshotOutput]:
        await self._assert_portfolio(
            user_id=user_id, portfolio_id=portfolio_id, account_id=account_id
        )
        rows = await self._pos_repo.list_current(
            user_id=user_id,
            portfolio_id=portfolio_id,
            account_id=account_id,
            include_zero=include_zero,
        )
        return [_to_position_output(r) for r in rows]

    async def list_position_history(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID | None = None,
        instrument_id: UUID | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[PositionSnapshotOutput], int]:
        await self._assert_portfolio(
            user_id=user_id, portfolio_id=portfolio_id, account_id=account_id
        )
        rows, total = await self._pos_repo.list_history(
            user_id=user_id,
            portfolio_id=portfolio_id,
            account_id=account_id,
            instrument_id=instrument_id,
            from_date=from_date,
            to_date=to_date,
            limit=limit,
            offset=offset,
        )
        return [_to_position_output(r) for r in rows], total

    async def get_latest_valuation(
        self, *, user_id: UUID, portfolio_id: UUID
    ) -> PortfolioValuationOutput | None:
        await self._assert_portfolio(user_id=user_id, portfolio_id=portfolio_id)
        row = await self._val_repo.get_latest(user_id=user_id, portfolio_id=portfolio_id)
        return _to_valuation_output(row) if row is not None else None

    async def list_valuations(
        self, *, user_id: UUID, portfolio_id: UUID, limit: int = 30, offset: int = 0
    ) -> tuple[list[PortfolioValuationOutput], int]:
        await self._assert_portfolio(user_id=user_id, portfolio_id=portfolio_id)
        rows, total = await self._val_repo.list_by_portfolio(
            user_id=user_id, portfolio_id=portfolio_id, limit=limit, offset=offset
        )
        return [_to_valuation_output(r) for r in rows], total

    async def list_imports(
        self, *, user_id: UUID, portfolio_id: UUID, limit: int = 50, offset: int = 0
    ) -> tuple[list[ExternalImportOutput], int]:
        await self._assert_portfolio(user_id=user_id, portfolio_id=portfolio_id)
        rows, total = await self._ing_repo.list_imports(
            user_id=user_id, portfolio_id=portfolio_id, limit=limit, offset=offset
        )
        return [
            ExternalImportOutput(
                id=r.id,
                portfolio_id=r.portfolio_id,
                account_id=r.account_id,
                source_type=r.source_type,
                original_filename=r.original_filename,
                file_sha256=r.file_sha256,
                status=r.status,
                total_rows=r.total_rows,
                valid_rows=r.valid_rows,
                duplicate_rows=r.duplicate_rows,
                error_rows=r.error_rows,
                committed_rows=r.committed_rows,
                statement_from=r.statement_from,
                statement_to=r.statement_to,
                committed_at=r.committed_at,
                created_at=r.created_at,
            )
            for r in rows
        ], total

    async def list_reconciliation_records(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ReconciliationRecordOutput], int]:
        await self._assert_portfolio(user_id=user_id, portfolio_id=portfolio_id)
        rows, total = await self._ing_repo.list_reconciliation_records(
            user_id=user_id,
            portfolio_id=portfolio_id,
            status=status,
            limit=limit,
            offset=offset,
        )
        return [
            ReconciliationRecordOutput(
                id=r.id,
                portfolio_id=r.portfolio_id,
                account_id=r.account_id,
                import_id=r.import_id,
                instrument_id=r.instrument_id,
                as_of_date=r.as_of_date,
                reconciliation_scope=r.reconciliation_scope,
                source_side=r.source_side,
                ledger_value=(
                    _fmt_recon_value(r.reconciliation_scope, r.ledger_value)
                    if r.ledger_value is not None
                    else None
                ),
                external_value=(
                    _fmt_recon_value(r.reconciliation_scope, r.external_value)
                    if r.external_value is not None
                    else None
                ),
                difference=(
                    _fmt_recon_value(r.reconciliation_scope, r.difference)
                    if r.difference is not None
                    else None
                ),
                tolerance_used=_fmt_recon_value(r.reconciliation_scope, r.tolerance_used),
                unit_or_currency=r.unit_or_currency,
                status=r.status,
                resolution_txn_id=r.resolution_txn_id,
                resolution_notes=r.resolution_notes,
                resolved_at=r.resolved_at,
            )
            for r in rows
        ], total


class MarketDataQueryService:
    """Read-only queries for ingested market prices and directional FX rates."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._repo = MarketDataRepository(db)
        self._inst_repo = InstrumentRepository(db)

    async def _provider_codes_by_id(self, provider_ids: set[UUID]) -> dict[UUID, str]:
        if not provider_ids:
            return {}
        stmt = select(DataProvider.id, DataProvider.code).where(
            DataProvider.id.in_(provider_ids)
        )
        return {pid: code for pid, code in (await self._db.execute(stmt)).all()}

    async def get_latest_price(
        self, *, instrument_id: UUID, is_adjusted: bool = False
    ) -> PriceHistoryOutput | None:
        inst = await self._inst_repo.get_by_id(instrument_id=instrument_id)
        if inst is None:
            raise NotFoundError(f"FinancialInstrument {instrument_id} not found.")
        row = await self._repo.get_latest_price(
            instrument_id=instrument_id, is_adjusted=is_adjusted
        )
        if row is None:
            return None
        codes = await self._provider_codes_by_id({row.provider_id})
        return _to_price_output(row, provider_code=codes.get(row.provider_id))

    async def list_price_history(
        self,
        *,
        instrument_id: UUID,
        is_adjusted: bool = False,
        start_date: date | None = None,
        end_date: date | None = None,
        limit: int = 100,
    ) -> list[PriceHistoryOutput]:
        inst = await self._inst_repo.get_by_id(instrument_id=instrument_id)
        if inst is None:
            raise NotFoundError(f"FinancialInstrument {instrument_id} not found.")
        rows = await self._repo.list_price_history(
            instrument_id=instrument_id,
            is_adjusted=is_adjusted,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
        )
        codes = await self._provider_codes_by_id({r.provider_id for r in rows})
        return [_to_price_output(r, provider_code=codes.get(r.provider_id)) for r in rows]

    async def get_latest_fx_rate(
        self, *, base_currency: str, quote_currency: str
    ) -> FxRateOutput | None:
        base_ccy = validate_fx_currency_code(base_currency, field_name="base_currency")
        quote_ccy = validate_fx_currency_code(quote_currency, field_name="quote_currency")
        row = await self._repo.get_latest_fx_rate(
            base_currency=base_ccy, quote_currency=quote_ccy
        )
        if row is None:
            return None
        codes = await self._provider_codes_by_id({row.provider_id})
        return _to_fx_output(row, provider_code=codes.get(row.provider_id))

    async def list_fx_rates(
        self,
        *,
        base_currency: str,
        quote_currency: str,
        start_date: date | None = None,
        end_date: date | None = None,
        limit: int = 100,
    ) -> list[FxRateOutput]:
        base_ccy = validate_fx_currency_code(base_currency, field_name="base_currency")
        quote_ccy = validate_fx_currency_code(quote_currency, field_name="quote_currency")
        rows = await self._repo.list_fx_rates(
            base_currency=base_ccy,
            quote_currency=quote_ccy,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
        )
        codes = await self._provider_codes_by_id({r.provider_id for r in rows})
        return [_to_fx_output(r, provider_code=codes.get(r.provider_id)) for r in rows]
