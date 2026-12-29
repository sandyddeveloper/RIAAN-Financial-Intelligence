"""Atomic cash-balance and deterministic WAC position-snapshot projection updates."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.decimal_ctx import (
    CALC_CONTEXT,
    quantize_fiat,
    quantize_price,
    quantize_qty,
    round_half_even_6,
)
from app.accounting.errors import InsufficientPositionError
from app.accounting.repositories.ledger import TransactionRepository
from app.accounting.repositories.projections import (
    CashBalanceRepository,
    PositionSnapshotRepository,
)
from app.accounting.types import EntryAccountType, EntryDirection, NegativeCashStatus, TxnType
from app.db.models.accounting import (
    CashBalance,
    FinancialInstrument,
    PositionSnapshot,
    Transaction,
    TransactionEntry,
)

_ZERO_FIAT = Decimal("0.000000")
_ZERO_QTY = Decimal("0.000000000000")
_ZERO_PRICE = Decimal("0.0000000000")


@dataclass
class _PosState:
    qty: Decimal
    cost_native: Decimal
    cost_base: Decimal
    realized_pnl_base: Decimal
    dividends_base: Decimal


@dataclass(frozen=True)
class _TxnPositionEffect:
    qty_delta: Decimal
    cost_native_delta: Decimal
    cost_base_delta: Decimal
    realized_pnl_delta: Decimal


def _resolve_cash_bucket(
    *, settlement_status: str, settlement_date: date | None, trade_date: date
) -> str:
    if settlement_status == "UNCONFIRMED":
        return "unconfirmed"
    if settlement_date is not None and settlement_date > trade_date:
        return "unsettled"
    return "settled"


def _compute_negative_cash_status(
    *, settled: Decimal, trade_date_balance: Decimal
) -> str:
    if trade_date_balance < _ZERO_FIAT:
        return NegativeCashStatus.NEGATIVE_CASH_OUT_OF_ORDER.value
    if settled < _ZERO_FIAT:
        return NegativeCashStatus.NEGATIVE_SETTLED_UNSETTLED_TIMING.value
    return NegativeCashStatus.OK.value


async def apply_ledger_projections(
    db: AsyncSession,
    *,
    txn: Transaction,
    entries: list[TransactionEntry],
    instruments: dict[UUID, FinancialInstrument],
    now_ts: datetime | None = None,
) -> None:
    """Atomically update ``CashBalance`` and ``PositionSnapshot`` for a posted/reversed txn."""
    recomputed_at = now_ts or datetime.now(timezone.utc)
    cash_repo = CashBalanceRepository(db)
    pos_repo = PositionSnapshotRepository(db)
    txn_repo = TransactionRepository(db)

    bucket = _resolve_cash_bucket(
        settlement_status=txn.settlement_status,
        settlement_date=txn.settlement_date,
        trade_date=txn.trade_date,
    )

    seen_instruments: set[UUID] = set()
    for entry in entries:
        if entry.entry_account_type == EntryAccountType.CASH.value:
            await _apply_cash_entry(
                cash_repo=cash_repo,
                txn=txn,
                entry=entry,
                bucket=bucket,
                recomputed_at=recomputed_at,
            )
        elif (
            entry.entry_account_type == EntryAccountType.ASSET_POSITION.value
            and entry.instrument_id is not None
        ):
            seen_instruments.add(entry.instrument_id)

    for instrument_id in seen_instruments:
        await _rebuild_position_from_date(
            pos_repo=pos_repo,
            txn_repo=txn_repo,
            txn=txn,
            instrument_id=instrument_id,
            instruments=instruments,
            recomputed_at=recomputed_at,
        )


async def _apply_cash_entry(
    *,
    cash_repo: CashBalanceRepository,
    txn: Transaction,
    entry: TransactionEntry,
    bucket: str,
    recomputed_at: datetime,
) -> None:
    bal = await cash_repo.get_for_update(
        user_id=txn.user_id,
        portfolio_id=txn.portfolio_id,
        account_id=txn.account_id,
        currency=entry.currency,
    )
    if bal is None:
        bal = CashBalance(
            user_id=txn.user_id,
            portfolio_id=txn.portfolio_id,
            account_id=txn.account_id,
            currency=entry.currency,
            trade_date_balance=_ZERO_FIAT,
            settled_balance=_ZERO_FIAT,
            unsettled_receivable=_ZERO_FIAT,
            unsettled_payable=_ZERO_FIAT,
            unsettled_balance=_ZERO_FIAT,
            unconfirmed_receivable=_ZERO_FIAT,
            unconfirmed_payable=_ZERO_FIAT,
            unconfirmed_balance=_ZERO_FIAT,
            available_balance=_ZERO_FIAT,
            negative_cash_status=NegativeCashStatus.OK.value,
            as_of_date=txn.trade_date,
            last_txn_id=txn.id,
            recomputed_at=recomputed_at,
        )

    signed_delta = (
        entry.amount if entry.direction == EntryDirection.DEBIT.value else -entry.amount
    )

    if bucket == "settled":
        bal.settled_balance = quantize_fiat(bal.settled_balance + signed_delta)
    elif bucket == "unsettled":
        if not txn.is_reversal:
            if signed_delta >= _ZERO_FIAT:
                bal.unsettled_receivable = quantize_fiat(bal.unsettled_receivable + signed_delta)
            else:
                bal.unsettled_payable = quantize_fiat(bal.unsettled_payable + (-signed_delta))
        else:
            if signed_delta < _ZERO_FIAT:
                bal.unsettled_receivable = quantize_fiat(
                    bal.unsettled_receivable + signed_delta
                )
            else:
                bal.unsettled_payable = quantize_fiat(bal.unsettled_payable - signed_delta)
    else:
        if not txn.is_reversal:
            if signed_delta >= _ZERO_FIAT:
                bal.unconfirmed_receivable = quantize_fiat(
                    bal.unconfirmed_receivable + signed_delta
                )
            else:
                bal.unconfirmed_payable = quantize_fiat(
                    bal.unconfirmed_payable + (-signed_delta)
                )
        else:
            if signed_delta < _ZERO_FIAT:
                bal.unconfirmed_receivable = quantize_fiat(
                    bal.unconfirmed_receivable + signed_delta
                )
            else:
                bal.unconfirmed_payable = quantize_fiat(
                    bal.unconfirmed_payable - signed_delta
                )

    bal.unsettled_balance = quantize_fiat(bal.unsettled_receivable - bal.unsettled_payable)
    bal.unconfirmed_balance = quantize_fiat(
        bal.unconfirmed_receivable - bal.unconfirmed_payable
    )
    bal.trade_date_balance = quantize_fiat(
        bal.settled_balance + bal.unsettled_balance + bal.unconfirmed_balance
    )
    bal.available_balance = quantize_fiat(
        bal.settled_balance - bal.unsettled_payable - bal.unconfirmed_payable
    )
    bal.negative_cash_status = _compute_negative_cash_status(
        settled=bal.settled_balance,
        trade_date_balance=bal.trade_date_balance,
    )
    if txn.trade_date >= bal.as_of_date:
        bal.as_of_date = txn.trade_date
    bal.last_txn_id = txn.id
    bal.recomputed_at = recomputed_at
    await cash_repo.save(bal)


def _compute_realized_pnl_delta(
    *,
    t: Transaction,
    t_entries: list[TransactionEntry],
    disposed_cost_base: Decimal,
) -> Decimal:
    rgl_legs = [
        e for e in t_entries if e.entry_account_type == EntryAccountType.REALIZED_GAIN_LOSS.value
    ]
    if rgl_legs:
        delta = _ZERO_FIAT
        for leg in rgl_legs:
            if leg.direction == EntryDirection.CREDIT.value:
                delta += leg.base_amount
            else:
                delta -= leg.base_amount
        return quantize_fiat(delta)

    if t.txn_type == TxnType.SELL.value:
        proceeds_base = sum(
            (
                e.base_amount
                for e in t_entries
                if e.direction == EntryDirection.DEBIT.value
                and e.entry_account_type
                in (EntryAccountType.CASH.value, EntryAccountType.COST_BASIS_CLEARING.value)
            ),
            _ZERO_FIAT,
        )
        return quantize_fiat(proceeds_base - disposed_cost_base)

    return _ZERO_FIAT


def _apply_txn_to_state(
    *,
    state: _PosState,
    t: Transaction,
    t_entries: list[TransactionEntry],
    instrument_id: UUID,
    effects_by_txn_id: dict[UUID, _TxnPositionEffect],
) -> None:
    if t.is_reversal and t.reverses_txn_id is not None and t.reverses_txn_id in effects_by_txn_id:
        orig_eff = effects_by_txn_id[t.reverses_txn_id]
        state.qty = quantize_qty(state.qty - orig_eff.qty_delta)
        if state.qty < _ZERO_QTY:
            raise InsufficientPositionError(
                f"Reversal {t.id} would result in negative quantity ({state.qty}) for {instrument_id}."
            )
        if state.qty == _ZERO_QTY:
            state.cost_native = _ZERO_FIAT
            state.cost_base = _ZERO_FIAT
        else:
            state.cost_native = max(_ZERO_FIAT, quantize_fiat(state.cost_native - orig_eff.cost_native_delta))
            state.cost_base = max(_ZERO_FIAT, quantize_fiat(state.cost_base - orig_eff.cost_base_delta))
        state.realized_pnl_base = quantize_fiat(state.realized_pnl_base - orig_eff.realized_pnl_delta)
        return

    inst_entries = [
        e
        for e in t_entries
        if e.entry_account_type == EntryAccountType.ASSET_POSITION.value
        and e.instrument_id == instrument_id
    ]
    qty_delta_total = _ZERO_QTY
    cost_native_delta_total = _ZERO_FIAT
    cost_base_delta_total = _ZERO_FIAT
    realized_delta_total = _ZERO_FIAT

    for entry in inst_entries:
        if entry.direction == EntryDirection.DEBIT.value:
            # Carrying acquisition cost (entry.amount already includes capitalized_fee_amount).
            acq_native = entry.amount
            acq_base = entry.base_amount
            state.qty = quantize_qty(state.qty + entry.quantity)
            state.cost_native = quantize_fiat(state.cost_native + acq_native)
            state.cost_base = quantize_fiat(state.cost_base + acq_base)

            qty_delta_total = quantize_qty(qty_delta_total + entry.quantity)
            cost_native_delta_total = quantize_fiat(cost_native_delta_total + acq_native)
            cost_base_delta_total = quantize_fiat(cost_base_delta_total + acq_base)
        else:
            sold_qty = entry.quantity
            if sold_qty > state.qty:
                raise InsufficientPositionError(
                    f"Insufficient position for instrument {instrument_id}: "
                    f"available={state.qty}, attempted_disposal={sold_qty}."
                )
            if sold_qty == _ZERO_QTY:
                disposed_native = _ZERO_FIAT
                disposed_base = _ZERO_FIAT
                state.qty = quantize_qty(state.qty)
            elif sold_qty == state.qty:
                disposed_native = state.cost_native
                disposed_base = state.cost_base
                state.qty = _ZERO_QTY
                state.cost_native = _ZERO_FIAT
                state.cost_base = _ZERO_FIAT
            else:
                ratio = CALC_CONTEXT.divide(sold_qty, state.qty)
                disposed_native = round_half_even_6(CALC_CONTEXT.multiply(state.cost_native, ratio))
                disposed_base = round_half_even_6(CALC_CONTEXT.multiply(state.cost_base, ratio))
                state.qty = quantize_qty(state.qty - sold_qty)
                state.cost_native = max(_ZERO_FIAT, quantize_fiat(state.cost_native - disposed_native))
                state.cost_base = max(_ZERO_FIAT, quantize_fiat(state.cost_base - disposed_base))

            rgl_delta = _compute_realized_pnl_delta(
                t=t, t_entries=t_entries, disposed_cost_base=disposed_base
            )
            state.realized_pnl_base = quantize_fiat(state.realized_pnl_base + rgl_delta)

            qty_delta_total = quantize_qty(qty_delta_total - sold_qty)
            cost_native_delta_total = quantize_fiat(cost_native_delta_total - disposed_native)
            cost_base_delta_total = quantize_fiat(cost_base_delta_total - disposed_base)
            realized_delta_total = quantize_fiat(realized_delta_total + rgl_delta)

    effects_by_txn_id[t.id] = _TxnPositionEffect(
        qty_delta=qty_delta_total,
        cost_native_delta=cost_native_delta_total,
        cost_base_delta=cost_base_delta_total,
        realized_pnl_delta=realized_delta_total,
    )


async def _rebuild_position_from_date(
    *,
    pos_repo: PositionSnapshotRepository,
    txn_repo: TransactionRepository,
    txn: Transaction,
    instrument_id: UUID,
    instruments: dict[UUID, FinancialInstrument],
    recomputed_at: datetime,
) -> None:
    """Rebuild ``PositionSnapshot`` rows in ``(trade_date, sequence_no)`` order from ``txn.trade_date``."""
    prior = await pos_repo.get_before_date(
        user_id=txn.user_id,
        portfolio_id=txn.portfolio_id,
        account_id=txn.account_id,
        instrument_id=instrument_id,
        before_date=txn.trade_date,
    )
    state = _PosState(
        qty=prior.quantity if prior is not None else _ZERO_QTY,
        cost_native=prior.cost_basis_native if prior is not None else _ZERO_FIAT,
        cost_base=prior.cost_basis_base if prior is not None else _ZERO_FIAT,
        realized_pnl_base=prior.realized_pnl_cum_base if prior is not None else _ZERO_FIAT,
        dividends_base=prior.dividends_cum_base if prior is not None else _ZERO_FIAT,
    )

    # Clear all snapshots on or after txn.trade_date and clear any prior is_latest flag.
    await pos_repo.delete_from_date(
        user_id=txn.user_id,
        portfolio_id=txn.portfolio_id,
        account_id=txn.account_id,
        instrument_id=instrument_id,
        from_date=txn.trade_date,
    )
    await pos_repo.clear_latest_flag(
        user_id=txn.user_id,
        portfolio_id=txn.portfolio_id,
        account_id=txn.account_id,
        instrument_id=instrument_id,
    )

    txns_to_replay = await txn_repo.list_instrument_activity_from_date(
        user_id=txn.user_id,
        portfolio_id=txn.portfolio_id,
        account_id=txn.account_id,
        instrument_id=instrument_id,
        from_date=txn.trade_date,
    )
    if not txns_to_replay:
        return

    inst = instruments.get(instrument_id)
    native_ccy = inst.currency if inst is not None else txn.currency
    effects_by_txn_id: dict[UUID, _TxnPositionEffect] = {}

    # Reversal-aware replay: any (original, reversal) pair whose both sides are in this
    # replay window cancels economically to zero, so intervening/subsequent transactions
    # recalculate WAC and realized P&L from the corrected economic history.
    window_txn_ids = {t.id for t in txns_to_replay}
    cancelled_txn_ids: set[UUID] = set()
    for t in txns_to_replay:
        if t.is_reversal and t.reverses_txn_id is not None and t.reverses_txn_id in window_txn_ids:
            cancelled_txn_ids.add(t.id)
            cancelled_txn_ids.add(t.reverses_txn_id)

    # Group by trade_date while replaying in exact (trade_date, sequence_no) order.
    snapshots_by_date: dict[date, _PosState] = {}
    for replay_txn in txns_to_replay:
        if replay_txn.id not in cancelled_txn_ids:
            replay_entries = await txn_repo.list_entries(transaction_id=replay_txn.id)
            _apply_txn_to_state(
                state=state,
                t=replay_txn,
                t_entries=replay_entries,
                instrument_id=instrument_id,
                effects_by_txn_id=effects_by_txn_id,
            )
        snapshots_by_date[replay_txn.trade_date] = _PosState(
            qty=state.qty,
            cost_native=state.cost_native,
            cost_base=state.cost_base,
            realized_pnl_base=state.realized_pnl_base,
            dividends_base=state.dividends_base,
        )

    latest_date = max(snapshots_by_date.keys())
    for snap_date, snap_state in sorted(snapshots_by_date.items()):
        if snap_state.qty == _ZERO_QTY:
            avg_native = _ZERO_PRICE
            avg_base = _ZERO_PRICE
        else:
            avg_native = quantize_price(CALC_CONTEXT.divide(snap_state.cost_native, snap_state.qty))
            avg_base = quantize_price(CALC_CONTEXT.divide(snap_state.cost_base, snap_state.qty))

        await pos_repo.save(
            PositionSnapshot(
                user_id=txn.user_id,
                portfolio_id=txn.portfolio_id,
                account_id=txn.account_id,
                instrument_id=instrument_id,
                as_of_date=snap_date,
                is_latest=(snap_date == latest_date),
                quantity=snap_state.qty,
                avg_cost_native=avg_native,
                avg_cost_base=avg_base,
                cost_basis_native=snap_state.cost_native,
                cost_basis_base=snap_state.cost_base,
                native_currency=native_ccy,
                base_currency=txn.base_currency,
                realized_pnl_cum_base=snap_state.realized_pnl_base,
                dividends_cum_base=snap_state.dividends_base,
                freshness_status="MISSING",
                valuation_status="INCOMPLETE",
                recomputed_at=recomputed_at,
            )
        )
