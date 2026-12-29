"""Shared strict Pydantic schema primitives for the accounting API."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict

from app.accounting.decimal_ctx import to_decimal


def _parse_strict_decimal(value: Any) -> Decimal:
    """Parse exact numeric input into ``Decimal``, rejecting binary floats and booleans."""
    try:
        return to_decimal(value, field_name="decimal_value")
    except TypeError as exc:
        raise ValueError(str(exc)) from exc


StrictDecimal = Annotated[Decimal, BeforeValidator(_parse_strict_decimal)]


class StrictRequestModel(BaseModel):
    """Base request model rejecting unexpected fields."""

    model_config = ConfigDict(extra="forbid")
