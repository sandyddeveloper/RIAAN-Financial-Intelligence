"""Deterministic Decimal context, validation, and quantization policy.

Matches docs/architecture/accounting/ACCOUNTING_ENGINE_ARCHITECTURE.md §4:
- Internal arithmetic uses IEEE decimal128-equivalent Context(prec=34, ROUND_HALF_EVEN).
- Binary float inputs are unconditionally rejected (never silently converted).
- Storage scales match PostgreSQL NUMERIC(p, s) definitions exactly.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation
from typing import Any

# Dedicated internal calculation context (never rely on ambient global context).
CALC_CONTEXT = Context(prec=34, rounding=ROUND_HALF_EVEN)

FIAT_QUANT = Decimal("0.000001")  # NUMERIC(24, 6)
QTY_QUANT = Decimal("0.000000000001")  # NUMERIC(28, 12)
PRICE_QUANT = Decimal("0.0000000001")  # NUMERIC(24, 10)
RATE_QUANT = Decimal("0.0000000001")  # NUMERIC(20, 10)
RATIO_QUANT = Decimal("0.0000000001")  # NUMERIC(20, 10)
RETURN_QUANT = Decimal("0.00000001")  # NUMERIC(14, 8)

DECIMAL_ZERO = Decimal("0")


def to_decimal(value: Any, *, field_name: str = "value") -> Decimal:
    """Parse an exact numeric input into a finite ``Decimal``.

    Explicitly rejects ``float``, ``bool``, ``None``, ``NaN``, ``Infinity``, and
    malformed strings so binary floating-point never enters the accounting domain.
    """
    if isinstance(value, bool):
        raise TypeError(f"{field_name} must not be bool; pass Decimal, int, or numeric string.")
    if isinstance(value, float):
        raise TypeError(
            f"{field_name} must not be float ({value!r}); pass Decimal, int, or numeric string."
        )
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{field_name} must not be an empty string.")
        try:
            result = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValueError(f"{field_name} is not a valid decimal string: {value!r}") from exc
    else:
        raise TypeError(
            f"{field_name} must be Decimal, int, or numeric string (got {type(value).__name__})."
        )

    if not result.is_finite():
        raise ValueError(f"{field_name} must be finite (NaN/Infinity rejected).")
    return result


def quantize_decimal(value: Any, quant: Decimal, *, field_name: str = "value") -> Decimal:
    """Quantize value using ``ROUND_HALF_EVEN`` under the 34-digit calculation context."""
    dec = to_decimal(value, field_name=field_name)
    try:
        return dec.quantize(quant, rounding=ROUND_HALF_EVEN, context=CALC_CONTEXT)
    except InvalidOperation as exc:
        raise ValueError(f"{field_name} overflows target scale {quant}: {dec!r}") from exc


def round_half_even_6(value: Any, *, field_name: str = "value") -> Decimal:
    """Banker's rounding to 6 decimal places (matches PostgreSQL ``round_half_even_6``)."""
    return quantize_decimal(value, FIAT_QUANT, field_name=field_name)


def quantize_fiat(value: Any, *, field_name: str = "amount") -> Decimal:
    return quantize_decimal(value, FIAT_QUANT, field_name=field_name)


def quantize_qty(value: Any, *, field_name: str = "quantity") -> Decimal:
    return quantize_decimal(value, QTY_QUANT, field_name=field_name)


def quantize_price(value: Any, *, field_name: str = "price") -> Decimal:
    return quantize_decimal(value, PRICE_QUANT, field_name=field_name)


def quantize_rate(value: Any, *, field_name: str = "rate") -> Decimal:
    return quantize_decimal(value, RATE_QUANT, field_name=field_name)


def quantize_ratio(value: Any, *, field_name: str = "ratio") -> Decimal:
    return quantize_decimal(value, RATIO_QUANT, field_name=field_name)


def quantize_return(value: Any, *, field_name: str = "return_value") -> Decimal:
    return quantize_decimal(value, RETURN_QUANT, field_name=field_name)


def format_exact_decimal(value: Decimal, quant: Decimal) -> str:
    """Return canonical fixed-point decimal string (no scientific notation)."""
    quantized = quantize_decimal(value, quant)
    # Normalize -0.000000 -> 0.000000 for canonical hashing & display.
    if quantized == DECIMAL_ZERO:
        quantized = DECIMAL_ZERO.quantize(quant)
    return f"{quantized:f}"
