"""Deterministic Decimal validation for transactions, journal legs, and fees."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import NoReturn
from uuid import UUID

from sqlalchemy.exc import IntegrityError

from app.accounting.decimal_ctx import (
    CALC_CONTEXT,
    quantize_fiat,
    quantize_price,
    quantize_qty,
    quantize_rate,
    round_half_even_6,
    to_decimal,
)
from app.accounting.errors import (
    AccountingError,
    CurrencyMismatchError,
    DuplicateTransactionError,
    FeeJournalMismatchError,
    InvalidFinancialValueError,
    UnbalancedJournalError,
)
from app.accounting.services.commands import FeeInput, PostTransactionCommand
from app.accounting.types import (
    EntryAccountType,
    EntryDirection,
    FeeType,
    Quantity,
    SettlementStatus,
    SourceType,
    TxnType,
    validate_iso_currency,
)
from app.db.models.accounting import FinancialInstrument

_SHA256_HEX_RE = re.compile(r"[0-9a-fA-F]{64}")


@dataclass(frozen=True)
class ValidatedLeg:
    line_no: int
    entry_account_type: EntryAccountType
    direction: EntryDirection
    amount: Decimal
    currency: str
    fx_rate_to_base: Decimal
    base_amount: Decimal
    base_currency: str
    instrument_id: UUID | None
    quantity: Decimal
    unit_price: Decimal | None
    capitalized_fee_amount: Decimal
    capitalized_fee_base_amount: Decimal
    memo: str | None


@dataclass(frozen=True)
class ValidatedFee:
    fee_type: FeeType
    is_tax: bool
    capitalized_in_cost: bool
    amount: Decimal
    currency: str
    fx_rate_to_base: Decimal
    base_amount: Decimal
    base_currency: str
    journal_entry_line_no: int
    fee_instrument_id: UUID | None
    fee_instrument_qty: Decimal | None
    notes: str | None


@dataclass(frozen=True)
class ValidatedTransaction:
    txn_type: TxnType
    source_type: SourceType
    settlement_status: SettlementStatus
    currency: str
    base_currency: str
    fx_rate_to_base: Decimal
    gross_amount: Decimal
    net_amount: Decimal
    total_fees: Decimal
    total_taxes: Decimal
    total_fees_base: Decimal
    total_taxes_base: Decimal
    dedup_hash: str
    legs: tuple[ValidatedLeg, ...]
    fees: tuple[ValidatedFee, ...]


def derive_scoped_dedup_hash(
    *,
    user_id: UUID,
    portfolio_id: UUID,
    account_id: UUID,
    idempotency_key: str | None,
    explicit_dedup_hash: str | None,
) -> str:
    """Resolve an exact 64-char SHA-256 dedup hash scoped to user + portfolio + account."""
    if explicit_dedup_hash is not None:
        if not isinstance(explicit_dedup_hash, str) or not _SHA256_HEX_RE.fullmatch(
            explicit_dedup_hash
        ):
            raise InvalidFinancialValueError(
                "dedup_hash must be an exact 64-character hexadecimal SHA-256 digest."
            )
        scoped_explicit = f"{user_id}:{portfolio_id}:{account_id}:explicit:{explicit_dedup_hash.lower()}"
        return hashlib.sha256(scoped_explicit.encode("utf-8")).hexdigest()

    if idempotency_key is None or not idempotency_key.strip():
        raise InvalidFinancialValueError(
            "Either idempotency_key or dedup_hash must be provided for transaction posting."
        )
    scoped_material = f"{user_id}:{portfolio_id}:{account_id}:{idempotency_key.strip()}"
    return hashlib.sha256(scoped_material.encode("utf-8")).hexdigest()


_DUPLICATE_TXN_CONSTRAINTS = frozenset(
    {
        "uq_transactions_portfolio_dedup_hash",
        "uq_transactions_unique_reversal_target",
        "uq_transaction_fees_unique_fee_reversal_target",
    }
)


def classify_integrity_error(exc: IntegrityError) -> NoReturn:
    """Map idempotency/duplicate-reversal unique violations to ``DuplicateTransactionError``; preserve others."""
    orig = getattr(exc, "orig", None)
    cause = getattr(orig, "__cause__", None) if orig is not None else None
    sqlstate = getattr(orig, "sqlstate", None) or getattr(cause, "sqlstate", None)
    constraint = getattr(orig, "constraint_name", None) or getattr(cause, "constraint_name", None)

    if sqlstate == "23505":
        if constraint in _DUPLICATE_TXN_CONSTRAINTS:
            raise DuplicateTransactionError(
                f"Duplicate transaction or reversal conflict ({constraint})."
            ) from exc
        raise AccountingError(
            f"Database unique constraint violation ({constraint or '23505'})."
        ) from exc
    if sqlstate in ("23503", "23514", "23502"):
        raise AccountingError(
            f"Database integrity constraint failed ({sqlstate}: {constraint or 'constraint'})."
        ) from exc
    raise exc


def _parse_enum[E](enum_cls: type[E], raw: str, *, field_name: str) -> E:
    try:
        return enum_cls(raw)  # type: ignore[call-arg]
    except ValueError as exc:
        raise InvalidFinancialValueError(f"Invalid {field_name}: {raw!r}.") from exc


def validate_post_command(
    cmd: PostTransactionCommand,
    *,
    portfolio_base_currency: str,
    instruments: dict[UUID, FinancialInstrument],
    dedup_hash: str,
) -> ValidatedTransaction:
    """Validate all transaction, leg, instrument, currency, balance, and fee invariants."""
    txn_type = _parse_enum(TxnType, cmd.txn_type, field_name="txn_type")
    if txn_type == TxnType.REVERSAL:
        raise InvalidFinancialValueError(
            "REVERSAL transactions must be created through ReversalService."
        )

    source_type = _parse_enum(SourceType, cmd.source_type, field_name="source_type")
    settlement_status = _parse_enum(
        SettlementStatus, cmd.settlement_status, field_name="settlement_status"
    )
    if settlement_status == SettlementStatus.UNCONFIRMED:
        if cmd.settlement_date is not None:
            raise InvalidFinancialValueError(
                "UNCONFIRMED settlement_status requires settlement_date to be None."
            )
    else:
        if cmd.settlement_date is None or cmd.settlement_date < cmd.trade_date:
            raise InvalidFinancialValueError(
                f"{settlement_status.value} requires settlement_date >= trade_date."
            )

    if txn_type == TxnType.ADJUSTMENT and (not cmd.notes or not cmd.notes.strip()):
        raise InvalidFinancialValueError("ADJUSTMENT transactions require non-empty notes.")
    if cmd.import_record_id is not None and cmd.import_id is None:
        raise InvalidFinancialValueError("import_record_id requires import_id.")
    if cmd.corporate_action_application_id is not None and cmd.corporate_action_id is None:
        raise InvalidFinancialValueError(
            "corporate_action_application_id requires corporate_action_id."
        )

    txn_ccy = validate_iso_currency(cmd.currency, field_name="currency")
    base_ccy = validate_iso_currency(portfolio_base_currency, field_name="base_currency")
    txn_fx = quantize_rate(cmd.fx_rate_to_base, field_name="fx_rate_to_base")
    if txn_fx <= Decimal("0"):
        raise InvalidFinancialValueError("fx_rate_to_base must be strictly positive.")

    gross_amount = quantize_fiat(cmd.gross_amount, field_name="gross_amount")
    if gross_amount < Decimal("0"):
        raise InvalidFinancialValueError("gross_amount must be non-negative.")
    net_amount = quantize_fiat(cmd.net_amount, field_name="net_amount")

    if len(cmd.legs) < 2:
        raise UnbalancedJournalError("Transaction must have at least 2 journal entries.")

    validated_legs = _validate_legs(
        cmd=cmd,
        base_ccy=base_ccy,
        instruments=instruments,
    )
    _validate_txn_semantics(
        txn_type=txn_type,
        is_external_cash_flow=cmd.is_external_cash_flow,
        legs=validated_legs,
    )
    _assert_journal_balanced(validated_legs)

    validated_fees, total_fees_base, total_taxes_base, total_fees, total_taxes = (
        _validate_fees(
            fees=cmd.fees,
            legs=validated_legs,
            txn_ccy=txn_ccy,
            txn_fx=txn_fx,
            base_ccy=base_ccy,
            instruments=instruments,
        )
    )

    return ValidatedTransaction(
        txn_type=txn_type,
        source_type=source_type,
        settlement_status=settlement_status,
        currency=txn_ccy,
        base_currency=base_ccy,
        fx_rate_to_base=txn_fx,
        gross_amount=gross_amount,
        net_amount=net_amount,
        total_fees=total_fees,
        total_taxes=total_taxes,
        total_fees_base=total_fees_base,
        total_taxes_base=total_taxes_base,
        dedup_hash=dedup_hash,
        legs=tuple(validated_legs),
        fees=tuple(validated_fees),
    )


def _validate_legs(
    *,
    cmd: PostTransactionCommand,
    base_ccy: str,
    instruments: dict[UUID, FinancialInstrument],
) -> list[ValidatedLeg]:
    validated: list[ValidatedLeg] = []
    for idx, leg in enumerate(cmd.legs, start=1):
        acct_type = _parse_enum(
            EntryAccountType, leg.entry_account_type, field_name="entry_account_type"
        )
        direction = _parse_enum(EntryDirection, leg.direction, field_name="direction")
        amount = quantize_fiat(leg.amount, field_name=f"legs[{idx}].amount")
        if amount < Decimal("0"):
            raise InvalidFinancialValueError(f"legs[{idx}].amount must be non-negative.")

        leg_ccy = validate_iso_currency(leg.currency, field_name=f"legs[{idx}].currency")
        if leg.base_currency is not None:
            leg_base_ccy = validate_iso_currency(
                leg.base_currency, field_name=f"legs[{idx}].base_currency"
            )
            if leg_base_ccy != base_ccy:
                raise CurrencyMismatchError(
                    f"legs[{idx}].base_currency {leg_base_ccy} does not match portfolio base_currency {base_ccy}."
                )

        leg_fx = quantize_rate(leg.fx_rate_to_base, field_name=f"legs[{idx}].fx_rate_to_base")
        if leg_fx <= Decimal("0"):
            raise InvalidFinancialValueError(f"legs[{idx}].fx_rate_to_base must be > 0.")

        if leg.base_amount is None:
            base_amount = round_half_even_6(
                CALC_CONTEXT.multiply(amount, leg_fx),
                field_name=f"legs[{idx}].base_amount",
            )
        else:
            base_amount = quantize_fiat(leg.base_amount, field_name=f"legs[{idx}].base_amount")
        if base_amount < Decimal("0"):
            raise InvalidFinancialValueError(f"legs[{idx}].base_amount must be non-negative.")

        cap_fee_amt = quantize_fiat(
            leg.capitalized_fee_amount, field_name=f"legs[{idx}].capitalized_fee_amount"
        )
        cap_fee_base = quantize_fiat(
            leg.capitalized_fee_base_amount,
            field_name=f"legs[{idx}].capitalized_fee_base_amount",
        )
        if cap_fee_amt < Decimal("0") or cap_fee_base < Decimal("0"):
            raise InvalidFinancialValueError("Capitalized fee amounts must be non-negative.")
        if cap_fee_amt > amount or cap_fee_base > base_amount:
            raise InvalidFinancialValueError(
                "Capitalized fee amounts cannot exceed leg amount/base_amount."
            )
        if acct_type != EntryAccountType.ASSET_POSITION and (
            cap_fee_amt != Decimal("0") or cap_fee_base != Decimal("0")
        ):
            raise FeeJournalMismatchError(
                "Only ASSET_POSITION legs may carry capitalized_fee_amount."
            )

        qty_dec = to_decimal(leg.quantity, field_name=f"legs[{idx}].quantity")
        if qty_dec < Decimal("0"):
            raise InvalidFinancialValueError(f"legs[{idx}].quantity must be non-negative.")

        if acct_type == EntryAccountType.ASSET_POSITION:
            if leg.instrument_id is None:
                raise InvalidFinancialValueError(
                    f"legs[{idx}] ASSET_POSITION requires instrument_id."
                )
            inst = instruments.get(leg.instrument_id)
            if inst is None or not inst.is_active:
                raise InvalidFinancialValueError(
                    f"Instrument {leg.instrument_id} does not exist or is inactive."
                )
            if leg_ccy != inst.currency:
                raise CurrencyMismatchError(
                    f"legs[{idx}].currency {leg_ccy} does not match instrument currency {inst.currency}."
                )
            if cmd.txn_subtype in ("cash_in_lieu", "bonus_fractional") or (
                cmd.source_type == "corporate_action"
                and cmd.txn_type in ("SPLIT", "BONUS", "MERGER", "DEMERGER")
            ):
                scale = 12
            else:
                scale = 0 if not inst.allows_fractional else inst.quantity_scale
            qty_obj = Quantity(qty_dec, precision_scale=scale)
            qty_dec = qty_obj.units
        else:
            qty_dec = quantize_qty(qty_dec, field_name=f"legs[{idx}].quantity")

        unit_price: Decimal | None = None
        if leg.unit_price is not None:
            unit_price = quantize_price(leg.unit_price, field_name=f"legs[{idx}].unit_price")
            if unit_price < Decimal("0"):
                raise InvalidFinancialValueError(f"legs[{idx}].unit_price must be non-negative.")

        validated.append(
            ValidatedLeg(
                line_no=idx,
                entry_account_type=acct_type,
                direction=direction,
                amount=amount,
                currency=leg_ccy,
                fx_rate_to_base=leg_fx,
                base_amount=base_amount,
                base_currency=base_ccy,
                instrument_id=leg.instrument_id,
                quantity=qty_dec,
                unit_price=unit_price,
                capitalized_fee_amount=cap_fee_amt,
                capitalized_fee_base_amount=cap_fee_base,
                memo=leg.memo,
            )
        )
    return validated


_ALLOWED_LEGS: dict[TxnType, frozenset[tuple[EntryAccountType, EntryDirection]]] = {
    TxnType.DEPOSIT: frozenset(
        {
            (EntryAccountType.CASH, EntryDirection.DEBIT),
            (EntryAccountType.EXTERNAL_CAPITAL, EntryDirection.CREDIT),
        }
    ),
    TxnType.WITHDRAWAL: frozenset(
        {
            (EntryAccountType.EXTERNAL_CAPITAL, EntryDirection.DEBIT),
            (EntryAccountType.CASH, EntryDirection.CREDIT),
        }
    ),
    TxnType.BUY: frozenset(
        {
            (EntryAccountType.ASSET_POSITION, EntryDirection.DEBIT),
            (EntryAccountType.CASH, EntryDirection.CREDIT),
            (EntryAccountType.COST_BASIS_CLEARING, EntryDirection.CREDIT),
            (EntryAccountType.EXPENSE_FEE, EntryDirection.DEBIT),
            (EntryAccountType.EXPENSE_TAX, EntryDirection.DEBIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.DEBIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.CREDIT),
        }
    ),
    TxnType.SELL: frozenset(
        {
            (EntryAccountType.ASSET_POSITION, EntryDirection.CREDIT),
            (EntryAccountType.CASH, EntryDirection.DEBIT),
            (EntryAccountType.COST_BASIS_CLEARING, EntryDirection.DEBIT),
            (EntryAccountType.EXPENSE_FEE, EntryDirection.DEBIT),
            (EntryAccountType.EXPENSE_TAX, EntryDirection.DEBIT),
            (EntryAccountType.REALIZED_GAIN_LOSS, EntryDirection.DEBIT),
            (EntryAccountType.REALIZED_GAIN_LOSS, EntryDirection.CREDIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.DEBIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.CREDIT),
        }
    ),
    TxnType.DIVIDEND: frozenset(
        {
            (EntryAccountType.CASH, EntryDirection.DEBIT),
            (EntryAccountType.EXPENSE_TAX, EntryDirection.DEBIT),
            (EntryAccountType.EXPENSE_FEE, EntryDirection.DEBIT),
            (EntryAccountType.INCOME_DIVIDEND, EntryDirection.CREDIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.DEBIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.CREDIT),
        }
    ),
    TxnType.INTEREST: frozenset(
        {
            (EntryAccountType.CASH, EntryDirection.DEBIT),
            (EntryAccountType.EXPENSE_TAX, EntryDirection.DEBIT),
            (EntryAccountType.EXPENSE_FEE, EntryDirection.DEBIT),
            (EntryAccountType.INCOME_INTEREST, EntryDirection.CREDIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.DEBIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.CREDIT),
        }
    ),
    TxnType.FEES: frozenset(
        {
            (EntryAccountType.EXPENSE_FEE, EntryDirection.DEBIT),
            (EntryAccountType.CASH, EntryDirection.CREDIT),
            (EntryAccountType.ASSET_POSITION, EntryDirection.CREDIT),
            (EntryAccountType.REALIZED_GAIN_LOSS, EntryDirection.DEBIT),
            (EntryAccountType.REALIZED_GAIN_LOSS, EntryDirection.CREDIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.DEBIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.CREDIT),
        }
    ),
    TxnType.TAX: frozenset(
        {
            (EntryAccountType.EXPENSE_TAX, EntryDirection.DEBIT),
            (EntryAccountType.CASH, EntryDirection.CREDIT),
            (EntryAccountType.ASSET_POSITION, EntryDirection.CREDIT),
            (EntryAccountType.REALIZED_GAIN_LOSS, EntryDirection.DEBIT),
            (EntryAccountType.REALIZED_GAIN_LOSS, EntryDirection.CREDIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.DEBIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.CREDIT),
        }
    ),
    TxnType.REINVESTMENT: frozenset(
        {
            (EntryAccountType.ASSET_POSITION, EntryDirection.DEBIT),
            (EntryAccountType.CASH, EntryDirection.CREDIT),
            (EntryAccountType.EXPENSE_FEE, EntryDirection.DEBIT),
            (EntryAccountType.EXPENSE_TAX, EntryDirection.DEBIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.DEBIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.CREDIT),
        }
    ),
    TxnType.SPLIT: frozenset(
        {
            (EntryAccountType.ASSET_POSITION, EntryDirection.DEBIT),
            (EntryAccountType.ASSET_POSITION, EntryDirection.CREDIT),
            (EntryAccountType.CORPORATE_ACTION_CLEARING, EntryDirection.DEBIT),
            (EntryAccountType.CORPORATE_ACTION_CLEARING, EntryDirection.CREDIT),
        }
    ),
    TxnType.BONUS: frozenset(
        {
            (EntryAccountType.ASSET_POSITION, EntryDirection.DEBIT),
            (EntryAccountType.ASSET_POSITION, EntryDirection.CREDIT),
            (EntryAccountType.CORPORATE_ACTION_CLEARING, EntryDirection.DEBIT),
            (EntryAccountType.CORPORATE_ACTION_CLEARING, EntryDirection.CREDIT),
        }
    ),
    TxnType.MERGER: frozenset(
        {
            (EntryAccountType.ASSET_POSITION, EntryDirection.DEBIT),
            (EntryAccountType.ASSET_POSITION, EntryDirection.CREDIT),
            (EntryAccountType.CORPORATE_ACTION_CLEARING, EntryDirection.DEBIT),
            (EntryAccountType.CORPORATE_ACTION_CLEARING, EntryDirection.CREDIT),
            (EntryAccountType.CASH, EntryDirection.DEBIT),
            (EntryAccountType.REALIZED_GAIN_LOSS, EntryDirection.DEBIT),
            (EntryAccountType.REALIZED_GAIN_LOSS, EntryDirection.CREDIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.DEBIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.CREDIT),
        }
    ),
    TxnType.TRANSFER_IN: frozenset(
        {
            (EntryAccountType.ASSET_POSITION, EntryDirection.DEBIT),
            (EntryAccountType.CASH, EntryDirection.DEBIT),
            (EntryAccountType.COST_BASIS_CLEARING, EntryDirection.CREDIT),
            (EntryAccountType.EXTERNAL_CAPITAL, EntryDirection.CREDIT),
            (EntryAccountType.EXPENSE_FEE, EntryDirection.DEBIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.DEBIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.CREDIT),
        }
    ),
    TxnType.TRANSFER_OUT: frozenset(
        {
            (EntryAccountType.ASSET_POSITION, EntryDirection.CREDIT),
            (EntryAccountType.CASH, EntryDirection.CREDIT),
            (EntryAccountType.COST_BASIS_CLEARING, EntryDirection.DEBIT),
            (EntryAccountType.EXTERNAL_CAPITAL, EntryDirection.DEBIT),
            (EntryAccountType.EXPENSE_FEE, EntryDirection.DEBIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.DEBIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.CREDIT),
        }
    ),
    TxnType.ADJUSTMENT: frozenset(
        {
            (EntryAccountType.CASH, EntryDirection.DEBIT),
            (EntryAccountType.CASH, EntryDirection.CREDIT),
            (EntryAccountType.ASSET_POSITION, EntryDirection.DEBIT),
            (EntryAccountType.ASSET_POSITION, EntryDirection.CREDIT),
            (EntryAccountType.ADJUSTMENT_SUSPENSE, EntryDirection.DEBIT),
            (EntryAccountType.ADJUSTMENT_SUSPENSE, EntryDirection.CREDIT),
            (EntryAccountType.COST_BASIS_CLEARING, EntryDirection.DEBIT),
            (EntryAccountType.COST_BASIS_CLEARING, EntryDirection.CREDIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.DEBIT),
            (EntryAccountType.FX_GAIN_LOSS, EntryDirection.CREDIT),
        }
    ),
}

_EXTERNAL_CF_REQUIRED = frozenset({TxnType.DEPOSIT, TxnType.WITHDRAWAL})
_EXTERNAL_CF_OPTIONAL = frozenset({TxnType.TRANSFER_IN, TxnType.TRANSFER_OUT})

_POSITIVE_QTY_TXN_TYPES = frozenset(
    {
        TxnType.BUY,
        TxnType.SELL,
        TxnType.REINVESTMENT,
        TxnType.SPLIT,
        TxnType.BONUS,
        TxnType.MERGER,
    }
)


def _validate_txn_semantics(
    *,
    txn_type: TxnType,
    is_external_cash_flow: bool,
    legs: list[ValidatedLeg],
) -> None:
    """Enforce strict allowed journal account/direction pairs, required legs, and asset quantities."""
    present = {(leg.entry_account_type, leg.direction) for leg in legs}
    acct_types = {leg.entry_account_type for leg in legs}
    asset_legs = [leg for leg in legs if leg.entry_account_type == EntryAccountType.ASSET_POSITION]

    if txn_type in _EXTERNAL_CF_REQUIRED:
        if not is_external_cash_flow:
            raise InvalidFinancialValueError(
                f"{txn_type.value} must set is_external_cash_flow=True."
            )
    elif txn_type not in _EXTERNAL_CF_OPTIONAL:
        if is_external_cash_flow:
            raise InvalidFinancialValueError(
                f"{txn_type.value} must set is_external_cash_flow=False."
            )

    allowed = _ALLOWED_LEGS.get(txn_type)
    if allowed is None:
        raise InvalidFinancialValueError(f"Unsupported transaction type {txn_type.value}.")
    disallowed = present - allowed
    if disallowed:
        formatted = sorted(f"{acct.value}:{dir_.value}" for acct, dir_ in disallowed)
        raise InvalidFinancialValueError(
            f"{txn_type.value} prohibits journal legs: {formatted}."
        )

    if txn_type in _POSITIVE_QTY_TXN_TYPES:
        for leg in asset_legs:
            if leg.quantity <= Decimal("0"):
                raise InvalidFinancialValueError(
                    f"{txn_type.value} ASSET_POSITION leg {leg.line_no} requires quantity > 0."
                )

    if txn_type == TxnType.DEPOSIT:
        if not is_external_cash_flow:
            raise InvalidFinancialValueError("DEPOSIT must set is_external_cash_flow=True.")
        if (EntryAccountType.CASH, EntryDirection.DEBIT) not in present or (
            EntryAccountType.EXTERNAL_CAPITAL,
            EntryDirection.CREDIT,
        ) not in present:
            raise InvalidFinancialValueError(
                "DEPOSIT requires DEBIT CASH and CREDIT EXTERNAL_CAPITAL legs."
            )
    elif txn_type == TxnType.WITHDRAWAL:
        if not is_external_cash_flow:
            raise InvalidFinancialValueError("WITHDRAWAL must set is_external_cash_flow=True.")
        if (EntryAccountType.EXTERNAL_CAPITAL, EntryDirection.DEBIT) not in present or (
            EntryAccountType.CASH,
            EntryDirection.CREDIT,
        ) not in present:
            raise InvalidFinancialValueError(
                "WITHDRAWAL requires DEBIT EXTERNAL_CAPITAL and CREDIT CASH legs."
            )
    elif txn_type == TxnType.BUY:
        has_asset_debit = (EntryAccountType.ASSET_POSITION, EntryDirection.DEBIT) in present
        has_funding_credit = (EntryAccountType.CASH, EntryDirection.CREDIT) in present or (
            EntryAccountType.COST_BASIS_CLEARING,
            EntryDirection.CREDIT,
        ) in present
        if not (has_asset_debit and has_funding_credit) or len(asset_legs) != 1:
            raise InvalidFinancialValueError(
                "BUY requires exactly 1 DEBIT ASSET_POSITION leg and CREDIT CASH/COST_BASIS_CLEARING."
            )
    elif txn_type == TxnType.SELL:
        has_asset_credit = (EntryAccountType.ASSET_POSITION, EntryDirection.CREDIT) in present
        has_proceeds_debit = (EntryAccountType.CASH, EntryDirection.DEBIT) in present or (
            EntryAccountType.COST_BASIS_CLEARING,
            EntryDirection.DEBIT,
        ) in present
        if not (has_asset_credit and has_proceeds_debit) or len(asset_legs) != 1:
            raise InvalidFinancialValueError(
                "SELL requires exactly 1 CREDIT ASSET_POSITION leg and DEBIT CASH/COST_BASIS_CLEARING."
            )
    elif txn_type == TxnType.DIVIDEND:
        if (EntryAccountType.CASH, EntryDirection.DEBIT) not in present or (
            EntryAccountType.INCOME_DIVIDEND,
            EntryDirection.CREDIT,
        ) not in present:
            raise InvalidFinancialValueError(
                "DIVIDEND requires DEBIT CASH and CREDIT INCOME_DIVIDEND."
            )
    elif txn_type == TxnType.INTEREST:
        if (EntryAccountType.CASH, EntryDirection.DEBIT) not in present or (
            EntryAccountType.INCOME_INTEREST,
            EntryDirection.CREDIT,
        ) not in present:
            raise InvalidFinancialValueError(
                "INTEREST requires DEBIT CASH and CREDIT INCOME_INTEREST."
            )
    elif txn_type == TxnType.FEES:
        if (EntryAccountType.EXPENSE_FEE, EntryDirection.DEBIT) not in present:
            raise InvalidFinancialValueError("FEES requires DEBIT EXPENSE_FEE.")
    elif txn_type == TxnType.TAX:
        if (EntryAccountType.EXPENSE_TAX, EntryDirection.DEBIT) not in present:
            raise InvalidFinancialValueError("TAX requires DEBIT EXPENSE_TAX.")
    elif txn_type == TxnType.REINVESTMENT:
        if (
            (EntryAccountType.ASSET_POSITION, EntryDirection.DEBIT) not in present
            or (EntryAccountType.CASH, EntryDirection.CREDIT) not in present
            or len(asset_legs) != 1
        ):
            raise InvalidFinancialValueError(
                "REINVESTMENT requires exactly 1 DEBIT ASSET_POSITION leg and CREDIT CASH."
            )
    elif txn_type in (TxnType.SPLIT, TxnType.BONUS):
        if (EntryAccountType.ASSET_POSITION, EntryDirection.DEBIT) not in present:
            raise InvalidFinancialValueError(
                f"{txn_type.value} requires a DEBIT ASSET_POSITION leg."
            )
    elif txn_type == TxnType.MERGER:
        if (EntryAccountType.ASSET_POSITION, EntryDirection.DEBIT) not in present or (
            EntryAccountType.ASSET_POSITION,
            EntryDirection.CREDIT,
        ) not in present:
            raise InvalidFinancialValueError(
                "MERGER requires both DEBIT and CREDIT ASSET_POSITION legs."
            )
    elif txn_type == TxnType.TRANSFER_IN:
        has_in = (EntryAccountType.ASSET_POSITION, EntryDirection.DEBIT) in present or (
            EntryAccountType.CASH,
            EntryDirection.DEBIT,
        ) in present
        if is_external_cash_flow:
            has_src = (EntryAccountType.EXTERNAL_CAPITAL, EntryDirection.CREDIT) in present
            if EntryAccountType.COST_BASIS_CLEARING in acct_types:
                raise InvalidFinancialValueError(
                    "External TRANSFER_IN (is_external_cash_flow=True) prohibits COST_BASIS_CLEARING."
                )
        else:
            has_src = (EntryAccountType.COST_BASIS_CLEARING, EntryDirection.CREDIT) in present
            if EntryAccountType.EXTERNAL_CAPITAL in acct_types:
                raise InvalidFinancialValueError(
                    "Intra-portfolio TRANSFER_IN (is_external_cash_flow=False) prohibits EXTERNAL_CAPITAL."
                )
        if not (has_in and has_src):
            raise InvalidFinancialValueError(
                "TRANSFER_IN requires DEBIT ASSET_POSITION/CASH and matching CREDIT EXTERNAL_CAPITAL/COST_BASIS_CLEARING."
            )
        for leg in asset_legs:
            if leg.quantity <= Decimal("0"):
                raise InvalidFinancialValueError("TRANSFER_IN ASSET_POSITION leg requires quantity > 0.")
    elif txn_type == TxnType.TRANSFER_OUT:
        has_out = (EntryAccountType.ASSET_POSITION, EntryDirection.CREDIT) in present or (
            EntryAccountType.CASH,
            EntryDirection.CREDIT,
        ) in present
        if is_external_cash_flow:
            has_dst = (EntryAccountType.EXTERNAL_CAPITAL, EntryDirection.DEBIT) in present
            if EntryAccountType.COST_BASIS_CLEARING in acct_types:
                raise InvalidFinancialValueError(
                    "External TRANSFER_OUT (is_external_cash_flow=True) prohibits COST_BASIS_CLEARING."
                )
        else:
            has_dst = (EntryAccountType.COST_BASIS_CLEARING, EntryDirection.DEBIT) in present
            if EntryAccountType.EXTERNAL_CAPITAL in acct_types:
                raise InvalidFinancialValueError(
                    "Intra-portfolio TRANSFER_OUT (is_external_cash_flow=False) prohibits EXTERNAL_CAPITAL."
                )
        if not (has_out and has_dst):
            raise InvalidFinancialValueError(
                "TRANSFER_OUT requires CREDIT ASSET_POSITION/CASH and matching DEBIT EXTERNAL_CAPITAL/COST_BASIS_CLEARING."
            )
        for leg in asset_legs:
            if leg.quantity <= Decimal("0"):
                raise InvalidFinancialValueError("TRANSFER_OUT ASSET_POSITION leg requires quantity > 0.")
    elif txn_type == TxnType.ADJUSTMENT:
        has_target = (
            EntryAccountType.CASH in acct_types or EntryAccountType.ASSET_POSITION in acct_types
        )
        has_offset = (
            EntryAccountType.ADJUSTMENT_SUSPENSE in acct_types
            or EntryAccountType.COST_BASIS_CLEARING in acct_types
        )
        if not (has_target and has_offset):
            raise InvalidFinancialValueError(
                "ADJUSTMENT requires at least one CASH/ASSET_POSITION leg and one ADJUSTMENT_SUSPENSE/COST_BASIS_CLEARING leg."
            )


def _assert_journal_balanced(legs: list[ValidatedLeg]) -> None:
    ccy_nets: dict[str, Decimal] = {}
    base_net = Decimal("0")
    for leg in legs:
        sign = Decimal("1") if leg.direction == EntryDirection.DEBIT else Decimal("-1")
        ccy_nets[leg.currency] = ccy_nets.get(leg.currency, Decimal("0")) + (sign * leg.amount)
        base_net += sign * leg.base_amount

    for ccy, net in ccy_nets.items():
        if net != Decimal("0"):
            raise UnbalancedJournalError(f"Journal is unbalanced in currency {ccy} (diff={net}).")
    if base_net != Decimal("0"):
        raise UnbalancedJournalError(f"Journal is unbalanced in base_currency (diff={base_net}).")


def _validate_fees(
    *,
    fees: tuple[FeeInput, ...],
    legs: list[ValidatedLeg],
    txn_ccy: str,
    txn_fx: Decimal,
    base_ccy: str,
    instruments: dict[UUID, FinancialInstrument],
) -> tuple[list[ValidatedFee], Decimal, Decimal, Decimal, Decimal]:
    legs_by_line = {leg.line_no: leg for leg in legs}
    validated_fees: list[ValidatedFee] = []
    fee_sums_by_line: dict[int, tuple[Decimal, Decimal]] = {}
    cap_sums_by_line: dict[int, tuple[Decimal, Decimal]] = {}

    for idx, fee in enumerate(fees, start=1):
        fee_type = _parse_enum(FeeType, fee.fee_type, field_name="fee_type")
        leg = legs_by_line.get(fee.journal_entry_line_no)
        if leg is None:
            raise FeeJournalMismatchError(
                f"fees[{idx}] references non-existent journal_entry_line_no {fee.journal_entry_line_no}."
            )

        if fee.capitalized_in_cost:
            if leg.entry_account_type != EntryAccountType.ASSET_POSITION:
                raise FeeJournalMismatchError(
                    f"Capitalized fee {idx} must link to ASSET_POSITION leg."
                )
            if leg.direction != EntryDirection.DEBIT:
                raise FeeJournalMismatchError(
                    f"Capitalized fee {idx} must link to DEBIT ASSET_POSITION leg."
                )
        elif fee.is_tax:
            if leg.entry_account_type != EntryAccountType.EXPENSE_TAX:
                raise FeeJournalMismatchError(f"Tax fee {idx} must link to EXPENSE_TAX leg.")
        else:
            if leg.entry_account_type != EntryAccountType.EXPENSE_FEE:
                raise FeeJournalMismatchError(f"Fee {idx} must link to EXPENSE_FEE leg.")

        fee_ccy = validate_iso_currency(fee.currency, field_name=f"fees[{idx}].currency")
        if fee_ccy != leg.currency:
            raise FeeJournalMismatchError(
                f"fees[{idx}] currency {fee_ccy} does not match leg currency {leg.currency}."
            )

        fee_amt = quantize_fiat(fee.amount, field_name=f"fees[{idx}].amount")
        if fee_amt < Decimal("0"):
            raise InvalidFinancialValueError(f"fees[{idx}].amount must be non-negative.")
        fee_fx = quantize_rate(fee.fx_rate_to_base, field_name=f"fees[{idx}].fx_rate_to_base")
        if fee_fx <= Decimal("0"):
            raise InvalidFinancialValueError(f"fees[{idx}].fx_rate_to_base must be > 0.")

        fee_base_amt = round_half_even_6(
            CALC_CONTEXT.multiply(fee_amt, fee_fx),
            field_name=f"fees[{idx}].base_amount",
        )

        fee_inst_qty: Decimal | None = None
        if fee.fee_instrument_id is not None:
            if fee.fee_instrument_qty is None:
                raise FeeJournalMismatchError(
                    f"fees[{idx}] with fee_instrument_id requires fee_instrument_qty."
                )
            inst = instruments.get(fee.fee_instrument_id)
            if inst is None or not inst.is_active:
                raise InvalidFinancialValueError(
                    f"Gas fee instrument {fee.fee_instrument_id} does not exist or is inactive."
                )
            qty_obj = Quantity(
                to_decimal(fee.fee_instrument_qty, field_name="fee_instrument_qty"),
                precision_scale=0 if not inst.allows_fractional else inst.quantity_scale,
            )
            fee_inst_qty = qty_obj.units
            if fee_inst_qty <= Decimal("0"):
                raise FeeJournalMismatchError("fee_instrument_qty must be > 0.")
            has_gas_leg = any(
                candidate.entry_account_type == EntryAccountType.ASSET_POSITION
                and candidate.instrument_id == fee.fee_instrument_id
                and candidate.quantity == fee_inst_qty
                and candidate.direction == EntryDirection.CREDIT
                for candidate in legs
            )
            if not has_gas_leg:
                raise FeeJournalMismatchError(
                    f"Crypto gas fee {idx} requires matching CREDIT ASSET_POSITION disposal leg."
                )
        elif fee.fee_instrument_qty is not None:
            raise FeeJournalMismatchError(
                f"fees[{idx}] fee_instrument_qty cannot be set without fee_instrument_id."
            )

        validated_fees.append(
            ValidatedFee(
                fee_type=fee_type,
                is_tax=fee.is_tax,
                capitalized_in_cost=fee.capitalized_in_cost,
                amount=fee_amt,
                currency=fee_ccy,
                fx_rate_to_base=fee_fx,
                base_amount=fee_base_amt,
                base_currency=base_ccy,
                journal_entry_line_no=fee.journal_entry_line_no,
                fee_instrument_id=fee.fee_instrument_id,
                fee_instrument_qty=fee_inst_qty,
                notes=fee.notes,
            )
        )

        target_map = cap_sums_by_line if fee.capitalized_in_cost else fee_sums_by_line
        prev_amt, prev_base = target_map.get(leg.line_no, (Decimal("0"), Decimal("0")))
        target_map[leg.line_no] = (prev_amt + fee_amt, prev_base + fee_base_amt)

    for leg in legs:
        if leg.entry_account_type in (EntryAccountType.EXPENSE_FEE, EntryAccountType.EXPENSE_TAX):
            s_amt, s_base = fee_sums_by_line.get(leg.line_no, (Decimal("0"), Decimal("0")))
            if s_amt != leg.amount or s_base != leg.base_amount:
                raise FeeJournalMismatchError(
                    f"Leg {leg.line_no} ({leg.entry_account_type.value}) totals ({leg.amount}/{leg.base_amount}) "
                    f"do not match itemized fees ({s_amt}/{s_base})."
                )
        elif leg.entry_account_type == EntryAccountType.ASSET_POSITION:
            c_amt, c_base = cap_sums_by_line.get(leg.line_no, (Decimal("0"), Decimal("0")))
            if c_amt != leg.capitalized_fee_amount or c_base != leg.capitalized_fee_base_amount:
                raise FeeJournalMismatchError(
                    f"Leg {leg.line_no} ASSET_POSITION capitalized fee totals "
                    f"({leg.capitalized_fee_amount}/{leg.capitalized_fee_base_amount}) "
                    f"do not match itemized capitalized fees ({c_amt}/{c_base})."
                )

    total_fees_base = sum(
        (f.base_amount for f in validated_fees if not f.is_tax), Decimal("0.000000")
    )
    total_taxes_base = sum(
        (f.base_amount for f in validated_fees if f.is_tax), Decimal("0.000000")
    )
    if all(f.currency == txn_ccy for f in validated_fees):
        total_fees = sum(
            (f.amount for f in validated_fees if not f.is_tax), Decimal("0.000000")
        )
        total_taxes = sum(
            (f.amount for f in validated_fees if f.is_tax), Decimal("0.000000")
        )
    else:
        total_fees = round_half_even_6(CALC_CONTEXT.divide(total_fees_base, txn_fx))
        total_taxes = round_half_even_6(CALC_CONTEXT.divide(total_taxes_base, txn_fx))

    return (
        validated_fees,
        quantize_fiat(total_fees_base),
        quantize_fiat(total_taxes_base),
        quantize_fiat(total_fees),
        quantize_fiat(total_taxes),
    )
