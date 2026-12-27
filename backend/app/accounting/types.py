"""Immutable domain value objects and canonical enums for RIAAN accounting.

Every value object enforces exact ``Decimal`` representation, rejects binary floats,
and validates currency codes, scales, and invariants at construction time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from app.accounting.decimal_ctx import (
    CALC_CONTEXT,
    FIAT_QUANT,
    PRICE_QUANT,
    QTY_QUANT,
    RATE_QUANT,
    format_exact_decimal,
    quantize_fiat,
    quantize_price,
    quantize_qty,
    quantize_rate,
    to_decimal,
)
from app.accounting.errors import CurrencyMismatchError, InvalidFinancialValueError

_ISO3_RE = re.compile(r"^[A-Z]{3}$")
_FX_CODE_RE = re.compile(r"^[A-Z0-9]{2,10}$")
_SHA256_HEX_RE = re.compile(r"[0-9a-fA-F]{64}")


def validate_iso_currency(code: str, *, field_name: str = "currency") -> str:
    """Validate an uppercase 3-character ISO-4217 currency code."""
    if not isinstance(code, str):
        raise InvalidFinancialValueError(f"{field_name} must be a string.")
    normalized = code.strip()
    if not _ISO3_RE.match(normalized):
        raise InvalidFinancialValueError(
            f"{field_name} must be an uppercase 3-letter ISO-4217 code (got {code!r})."
        )
    return normalized


def validate_fx_currency_code(code: str, *, field_name: str = "currency") -> str:
    """Validate an uppercase currency/stablecoin ticker code (2..10 ASCII chars)."""
    if not isinstance(code, str):
        raise InvalidFinancialValueError(f"{field_name} must be a string.")
    normalized = code.strip()
    if not _FX_CODE_RE.match(normalized):
        raise InvalidFinancialValueError(
            f"{field_name} must be an uppercase 2-10 character ticker code (got {code!r})."
        )
    return normalized


class AssetGroup(StrEnum):
    EQUITY = "equity"
    MUTUAL_FUND = "mutual_fund"
    ETF = "etf"
    CRYPTO = "crypto"
    CASH = "cash"


class CostBasisMethod(StrEnum):
    FIFO = "fifo"
    WEIGHTED_AVERAGE = "weighted_average"
    SPECIFIC_ID = "specific_id"


class ValuationBasis(StrEnum):
    MARKET_CLOSE = "market_close"
    NAV_EOD = "nav_eod"
    SPOT_24X7 = "spot_24x7"
    PAR_VALUE = "par_value"


class TxnType(StrEnum):
    BUY = "BUY"
    SELL = "SELL"
    DEPOSIT = "DEPOSIT"
    WITHDRAWAL = "WITHDRAWAL"
    DIVIDEND = "DIVIDEND"
    INTEREST = "INTEREST"
    FEES = "FEES"
    TAX = "TAX"
    SPLIT = "SPLIT"
    BONUS = "BONUS"
    MERGER = "MERGER"
    REINVESTMENT = "REINVESTMENT"
    TRANSFER_IN = "TRANSFER_IN"
    TRANSFER_OUT = "TRANSFER_OUT"
    ADJUSTMENT = "ADJUSTMENT"
    REVERSAL = "REVERSAL"


class SettlementStatus(StrEnum):
    CONFIRMED = "CONFIRMED"
    INFERRED_CALENDAR = "INFERRED_CALENDAR"
    UNCONFIRMED = "UNCONFIRMED"


class SourceType(StrEnum):
    MANUAL = "manual"
    GROWW_CSV = "groww_csv"
    GROWW_XLSX = "groww_xlsx"
    CAS_CAMS = "cas_cams"
    CAS_KFINTECH = "cas_kfintech"
    CAS_NSDL_CDSL = "cas_nsdl_cdsl"
    GENERIC_CSV = "generic_csv"
    BROKER_SYNC = "broker_sync"
    CORPORATE_ACTION = "corporate_action"
    SYSTEM_REVERSAL = "system_reversal"
    ADJUSTMENT = "adjustment"


class EntryAccountType(StrEnum):
    CASH = "CASH"
    ASSET_POSITION = "ASSET_POSITION"
    COST_BASIS_CLEARING = "COST_BASIS_CLEARING"
    EXTERNAL_CAPITAL = "EXTERNAL_CAPITAL"
    INCOME_DIVIDEND = "INCOME_DIVIDEND"
    INCOME_INTEREST = "INCOME_INTEREST"
    EXPENSE_FEE = "EXPENSE_FEE"
    EXPENSE_TAX = "EXPENSE_TAX"
    REALIZED_GAIN_LOSS = "REALIZED_GAIN_LOSS"
    FX_GAIN_LOSS = "FX_GAIN_LOSS"
    CORPORATE_ACTION_CLEARING = "CORPORATE_ACTION_CLEARING"
    ADJUSTMENT_SUSPENSE = "ADJUSTMENT_SUSPENSE"


class EntryDirection(StrEnum):
    DEBIT = "DEBIT"
    CREDIT = "CREDIT"


class FeeType(StrEnum):
    BROKERAGE = "BROKERAGE"
    STT = "STT"
    EXCHANGE_TXN_FEE = "EXCHANGE_TXN_FEE"
    SEBI_FEE = "SEBI_FEE"
    STAMP_DUTY = "STAMP_DUTY"
    GST = "GST"
    DP_CHARGE = "DP_CHARGE"
    EXIT_LOAD = "EXIT_LOAD"
    NETWORK_GAS_FEE = "NETWORK_GAS_FEE"
    TDS = "TDS"
    FOREIGN_WITHHOLDING_TAX = "FOREIGN_WITHHOLDING_TAX"
    SECURITIES_TAX = "SECURITIES_TAX"
    CLEARING_FEE = "CLEARING_FEE"
    FX_SPREAD = "FX_SPREAD"
    OTHER_FEE = "OTHER_FEE"
    OTHER_TAX = "OTHER_TAX"


class CorporateActionType(StrEnum):
    SPLIT = "SPLIT"
    REVERSE_SPLIT = "REVERSE_SPLIT"
    BONUS = "BONUS"
    DIVIDEND = "DIVIDEND"
    DIVIDEND_REINVEST = "DIVIDEND_REINVEST"
    MERGER = "MERGER"
    DEMERGER = "DEMERGER"
    RIGHTS_ISSUE = "RIGHTS_ISSUE"
    SYMBOL_CHANGE = "SYMBOL_CHANGE"
    ISIN_CHANGE = "ISIN_CHANGE"


class CorporateActionEventStatus(StrEnum):
    ANNOUNCED = "announced"
    VERIFIED = "verified"
    CANCELLED = "cancelled"
    SUPERSEDED = "superseded"


class CorporateActionAppStatus(StrEnum):
    PENDING = "PENDING"
    PREVIEWED = "PREVIEWED"
    APPROVED = "APPROVED"
    APPLIED = "APPLIED"
    SKIPPED_DUPLICATE = "SKIPPED_DUPLICATE"
    SKIPPED_INELIGIBLE = "SKIPPED_INELIGIBLE"
    FAILED = "FAILED"
    REVERSED = "REVERSED"


class DuplicateCheckStatus(StrEnum):
    NOT_CHECKED = "NOT_CHECKED"
    NO_MATCH = "NO_MATCH"
    MATCHED_EXTERNAL_TXN = "MATCHED_EXTERNAL_TXN"
    AMBIGUOUS_REVIEW = "AMBIGUOUS_REVIEW"


class DividendType(StrEnum):
    CASH_DIVIDEND = "CASH_DIVIDEND"
    INTERIM = "INTERIM"
    FINAL = "FINAL"
    SPECIAL = "SPECIAL"
    IDCW_PAYOUT = "IDCW_PAYOUT"
    IDCW_REINVEST = "IDCW_REINVEST"
    DRIP = "DRIP"
    INTEREST_DIST = "INTEREST_DIST"


class NegativeCashStatus(StrEnum):
    OK = "OK"
    NEGATIVE_SETTLED_UNSETTLED_TIMING = "NEGATIVE_SETTLED_UNSETTLED_TIMING"
    NEGATIVE_CASH_OUT_OF_ORDER = "NEGATIVE_CASH_OUT_OF_ORDER"


class FreshnessStatus(StrEnum):
    FRESH = "FRESH"
    DELAYED = "DELAYED"
    STALE = "STALE"
    MISSING = "MISSING"


class ValuationStatus(StrEnum):
    COMPLETE = "COMPLETE"
    ESTIMATED = "ESTIMATED"
    INCOMPLETE = "INCOMPLETE"


class PriceType(StrEnum):
    EOD_CLOSE = "EOD_CLOSE"
    NAV = "NAV"
    SPOT = "SPOT"
    DELAYED = "DELAYED"
    MANUAL = "MANUAL"


class RateType(StrEnum):
    REFERENCE_EOD = "REFERENCE_EOD"
    SPOT = "SPOT"
    MANUAL = "MANUAL"
    INVERSE_DERIVED = "INVERSE_DERIVED"


class ImportStatus(StrEnum):
    UPLOADED = "UPLOADED"
    PARSED = "PARSED"
    VALIDATED = "VALIDATED"
    PREVIEWED = "PREVIEWED"
    COMMITTED = "COMMITTED"
    PARTIALLY_FAILED = "PARTIALLY_FAILED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class ImportRecordStatus(StrEnum):
    STAGED = "STAGED"
    VALID = "VALID"
    INVALID = "INVALID"
    DUPLICATE_EXACT = "DUPLICATE_EXACT"
    DUPLICATE_SUSPECTED = "DUPLICATE_SUSPECTED"
    COMMITTED = "COMMITTED"
    SKIPPED_BY_USER = "SKIPPED_BY_USER"


class ReconciliationScope(StrEnum):
    HOLDING_QTY = "HOLDING_QTY"
    COST_BASIS = "COST_BASIS"
    CASH_BALANCE = "CASH_BALANCE"
    MISSING_IN_LEDGER = "MISSING_IN_LEDGER"
    MISSING_IN_EXTERNAL = "MISSING_IN_EXTERNAL"
    FOLIO_MISMATCH = "FOLIO_MISMATCH"


class ReconciliationStatus(StrEnum):
    MATCHED = "MATCHED"
    WITHIN_TOLERANCE = "WITHIN_TOLERANCE"
    DISCREPANCY_OPEN = "DISCREPANCY_OPEN"
    RESOLVED_BY_ADJUSTMENT = "RESOLVED_BY_ADJUSTMENT"
    RESOLVED_BY_IMPORT = "RESOLVED_BY_IMPORT"
    ACCEPTED_VARIANCE = "ACCEPTED_VARIANCE"


@dataclass(frozen=True)
class Money:
    """Immutable monetary value bound to an uppercase ISO-4217 currency code."""

    amount: Decimal
    currency: str

    def __post_init__(self) -> None:
        normalized_amount = quantize_fiat(self.amount, field_name="Money.amount")
        normalized_currency = validate_iso_currency(self.currency, field_name="Money.currency")
        object.__setattr__(self, "amount", normalized_amount)
        object.__setattr__(self, "currency", normalized_currency)

    def _assert_same_currency(self, other: Money) -> None:
        if self.currency != other.currency:
            raise CurrencyMismatchError(
                f"Cannot combine {self.currency} and {other.currency} without explicit ExchangeRate."
            )

    def __add__(self, other: Money) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        self._assert_same_currency(other)
        return Money(amount=CALC_CONTEXT.add(self.amount, other.amount), currency=self.currency)

    def __sub__(self, other: Money) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        self._assert_same_currency(other)
        return Money(amount=CALC_CONTEXT.subtract(self.amount, other.amount), currency=self.currency)

    def __neg__(self) -> Money:
        return Money(amount=-self.amount, currency=self.currency)

    def scale(self, factor: Decimal | int | str) -> Money:
        f = to_decimal(factor, field_name="factor")
        return Money(amount=CALC_CONTEXT.multiply(self.amount, f), currency=self.currency)

    def to_str(self) -> str:
        return format_exact_decimal(self.amount, FIAT_QUANT)


@dataclass(frozen=True)
class Quantity:
    """Immutable non-negative unit quantity (short positions deferred beyond Task 3.2)."""

    units: Decimal
    precision_scale: int = 12

    def __post_init__(self) -> None:
        if (
            isinstance(self.precision_scale, bool)
            or not isinstance(self.precision_scale, int)
            or not (0 <= self.precision_scale <= 12)
        ):
            raise InvalidFinancialValueError("Quantity.precision_scale must be an integer in [0, 12].")
        dec = to_decimal(self.units, field_name="Quantity.units")
        if dec < Decimal("0"):
            raise InvalidFinancialValueError("Quantity.units must be non-negative (short positions deferred).")
        scale_quant = Decimal(10) ** (-self.precision_scale)
        # Reject excess precision rather than silently truncating units!
        if dec != dec.quantize(scale_quant, context=CALC_CONTEXT):
            raise InvalidFinancialValueError(
                f"Quantity {dec!r} exceeds allowed precision_scale={self.precision_scale}."
            )
        quantized = quantize_qty(dec, field_name="Quantity.units")
        object.__setattr__(self, "units", quantized)

    def to_str(self) -> str:
        return format_exact_decimal(self.units, QTY_QUANT)


@dataclass(frozen=True)
class ExchangeRate:
    """Directional FX rate: ``1 base_currency = rate quote_currency``."""

    base_currency: str
    quote_currency: str
    rate: Decimal
    as_of_date: date
    provider_id: UUID | None = None

    def __post_init__(self) -> None:
        base = validate_fx_currency_code(self.base_currency, field_name="ExchangeRate.base_currency")
        quote = validate_fx_currency_code(self.quote_currency, field_name="ExchangeRate.quote_currency")
        if base == quote:
            raise InvalidFinancialValueError("ExchangeRate base_currency and quote_currency must differ.")
        rate_dec = quantize_rate(self.rate, field_name="ExchangeRate.rate")
        if rate_dec <= Decimal("0"):
            raise InvalidFinancialValueError("ExchangeRate.rate must be strictly positive.")
        object.__setattr__(self, "base_currency", base)
        object.__setattr__(self, "quote_currency", quote)
        object.__setattr__(self, "rate", rate_dec)

    def convert(self, money: Money) -> Money:
        """Convert ``money`` from ``base_currency`` into ``quote_currency``."""
        if money.currency != self.base_currency:
            raise CurrencyMismatchError(
                f"ExchangeRate {self.base_currency}/{self.quote_currency} cannot convert {money.currency}."
            )
        converted = CALC_CONTEXT.multiply(money.amount, self.rate)
        return Money(amount=converted, currency=self.quote_currency)

    def invert(self) -> ExchangeRate:
        """Return inverse directional rate ``quote_currency -> base_currency``."""
        inv_rate = CALC_CONTEXT.divide(Decimal("1"), self.rate)
        return ExchangeRate(
            base_currency=self.quote_currency,
            quote_currency=self.base_currency,
            rate=inv_rate,
            as_of_date=self.as_of_date,
            provider_id=self.provider_id,
        )

    def to_str(self) -> str:
        return format_exact_decimal(self.rate, RATE_QUANT)


@dataclass(frozen=True)
class Ratio:
    """Exact positive rational ratio (splits, bonus, merger, demerger)."""

    numerator: Decimal
    denominator: Decimal

    def __post_init__(self) -> None:
        num = to_decimal(self.numerator, field_name="Ratio.numerator")
        den = to_decimal(self.denominator, field_name="Ratio.denominator")
        if num <= Decimal("0") or den <= Decimal("0"):
            raise InvalidFinancialValueError("Ratio numerator and denominator must both be > 0.")
        object.__setattr__(self, "numerator", num)
        object.__setattr__(self, "denominator", den)

    def apply_to(self, value: Decimal | int | str) -> Decimal:
        dec = to_decimal(value, field_name="value")
        return CALC_CONTEXT.divide(CALC_CONTEXT.multiply(dec, self.numerator), self.denominator)


@dataclass(frozen=True)
class DataFreshness:
    """Explicit freshness metadata attached to every valuation/position DTO."""

    status: FreshnessStatus
    age_seconds: int
    threshold_seconds: int
    market_session_note: str | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.age_seconds, bool)
            or not isinstance(self.age_seconds, int)
            or isinstance(self.threshold_seconds, bool)
            or not isinstance(self.threshold_seconds, int)
        ):
            raise InvalidFinancialValueError(
                "DataFreshness requires integer age_seconds and threshold_seconds (booleans rejected)."
            )
        if self.age_seconds < 0 or self.threshold_seconds <= 0:
            raise InvalidFinancialValueError("DataFreshness requires age_seconds >= 0 and threshold_seconds > 0.")


@dataclass(frozen=True)
class PriceQuote:
    """Provenance-tagged market price / NAV / crypto spot quote (never fabricated)."""

    instrument_id: UUID
    price: Decimal
    currency: str
    price_type: PriceType
    price_timestamp: datetime
    provider_id: UUID
    freshness: DataFreshness
    is_adjusted: bool = False

    def __post_init__(self) -> None:
        price_dec = quantize_price(self.price, field_name="PriceQuote.price")
        if price_dec < Decimal("0"):
            raise InvalidFinancialValueError("PriceQuote.price must be non-negative.")
        currency_code = validate_iso_currency(self.currency, field_name="PriceQuote.currency")
        object.__setattr__(self, "price", price_dec)
        object.__setattr__(self, "currency", currency_code)

    def to_str(self) -> str:
        return format_exact_decimal(self.price, PRICE_QUANT)


@dataclass(frozen=True)
class SourceProvenance:
    """Immutable provenance attached to every committed ledger transaction."""

    source_type: SourceType
    dedup_hash: str
    import_id: UUID | None = None
    import_record_id: UUID | None = None
    broker_connection_id: UUID | None = None
    external_ref_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.dedup_hash, str) or not _SHA256_HEX_RE.fullmatch(self.dedup_hash):
            raise InvalidFinancialValueError("SourceProvenance.dedup_hash must be a 64-char SHA-256 hex digest.")
        if self.import_record_id is not None and self.import_id is None:
            raise InvalidFinancialValueError("SourceProvenance.import_record_id requires import_id.")
