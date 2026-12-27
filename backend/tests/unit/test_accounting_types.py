"""Offline unit tests for accounting Decimal policy, value objects, errors, and preview hash."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from app.accounting import (
    CALC_CONTEXT,
    DuplicateTransactionError,
    ExchangeRate,
    Money,
    PriceQuote,
    PriceType,
    Quantity,
    Ratio,
    SourceProvenance,
    SourceType,
    StaleCorporateActionPreviewError,
    canonical_preview_payload,
    compute_preview_sha256,
    quantize_fiat,
    quantize_qty,
    round_half_even_6,
    to_decimal,
)
from app.accounting.errors import CurrencyMismatchError, InvalidFinancialValueError
from app.accounting.types import DataFreshness, FreshnessStatus

pytestmark = pytest.mark.unit


def test_calc_context_uses_34_digits_banker_rounding() -> None:
    assert CALC_CONTEXT.prec == 34
    assert round_half_even_6(Decimal("0.0000005")) == Decimal("0.000000")
    assert round_half_even_6(Decimal("0.0000015")) == Decimal("0.000002")
    assert round_half_even_6(Decimal("0.0000025")) == Decimal("0.000002")
    assert round_half_even_6(Decimal("-0.0000015")) == Decimal("-0.000002")


@pytest.mark.parametrize("bad_value", [1.23, 0.0, True, False, None, object()])
def test_to_decimal_rejects_float_bool_none_and_objects(bad_value: object) -> None:
    with pytest.raises(TypeError):
        to_decimal(bad_value)


@pytest.mark.parametrize("bad_str", ["", "   ", "NaN", "Infinity", "-Infinity", "abc"])
def test_to_decimal_rejects_invalid_and_non_finite_strings(bad_str: str) -> None:
    with pytest.raises(ValueError):
        to_decimal(bad_str)


def test_money_arithmetic_currency_safety_and_formatting() -> None:
    a = Money(Decimal("100.123456"), "INR")
    b = Money(Decimal("25.000004"), "INR")
    assert (a + b) == Money(Decimal("125.123460"), "INR")
    assert (a - b) == Money(Decimal("75.123452"), "INR")
    assert (-a).to_str() == "-100.123456"
    assert Money(Decimal("-0.0000001"), "INR").to_str() == "0.000000"
    assert a.scale("2").to_str() == "200.246912"

    usd = Money(Decimal("10"), "USD")
    with pytest.raises(CurrencyMismatchError):
        _ = a + usd
    with pytest.raises(CurrencyMismatchError):
        _ = a - usd
    with pytest.raises(InvalidFinancialValueError):
        Money(Decimal("10"), "inr")
    with pytest.raises(TypeError):
        Money(10.5, "INR")  # type: ignore[arg-type]


def test_quantity_scale_and_non_negative_enforcement() -> None:
    whole_share = Quantity(Decimal("10"), precision_scale=0)
    assert whole_share.to_str() == "10.000000000000"

    btc = Quantity("0.00012345", precision_scale=8)
    assert btc.to_str() == "0.000123450000"

    with pytest.raises(InvalidFinancialValueError):
        Quantity("1.5", precision_scale=0)
    with pytest.raises(InvalidFinancialValueError):
        Quantity("-1", precision_scale=0)
    with pytest.raises(InvalidFinancialValueError):
        Quantity("1.00001", precision_scale=4)
    with pytest.raises(TypeError):
        Quantity(0.5, precision_scale=4)  # type: ignore[arg-type]
    for bad_scale in (True, False, 2.0, "2", None):
        with pytest.raises(InvalidFinancialValueError):
            Quantity("1", precision_scale=bad_scale)  # type: ignore[arg-type]


def test_exchange_rate_convert_and_invert() -> None:
    fx = ExchangeRate("USD", "INR", Decimal("84.5000000000"), date(2026, 12, 24))
    inr = fx.convert(Money(Decimal("100"), "USD"))
    assert inr == Money(Decimal("8450.000000"), "INR")

    inv = fx.invert()
    assert inv.base_currency == "INR"
    assert inv.quote_currency == "USD"
    back = inv.convert(inr)
    assert back == Money(Decimal("100.000000"), "USD")

    with pytest.raises(CurrencyMismatchError):
        fx.convert(Money(Decimal("10"), "EUR"))
    with pytest.raises(InvalidFinancialValueError):
        ExchangeRate("USD", "USD", Decimal("1"), date(2026, 12, 24))
    with pytest.raises(InvalidFinancialValueError):
        ExchangeRate("USD", "INR", Decimal("0"), date(2026, 12, 24))

    # Stablecoin ticker allowed explicitly (never assumed equal to USD)
    usdt = ExchangeRate("USDT", "INR", Decimal("86.12"), date(2026, 12, 24))
    assert usdt.base_currency == "USDT"


def test_ratio_and_quantizers() -> None:
    split_5_1 = Ratio(5, 1)
    assert split_5_1.apply_to(10) == Decimal("50")
    assert quantize_fiat("12.3456789") == Decimal("12.345679")
    assert quantize_qty("1.0000000000015") == Decimal("1.000000000002")
    with pytest.raises(InvalidFinancialValueError):
        Ratio(0, 1)
    with pytest.raises(InvalidFinancialValueError):
        Ratio(1, -2)


def test_price_quote_and_provenance_validation() -> None:
    fresh = DataFreshness(status=FreshnessStatus.FRESH, age_seconds=30, threshold_seconds=3600)
    quote = PriceQuote(
        instrument_id=uuid4(),
        price=Decimal("1850.50"),
        currency="INR",
        price_type=PriceType.EOD_CLOSE,
        price_timestamp=datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
        provider_id=uuid4(),
        freshness=fresh,
    )
    assert quote.to_str() == "1850.5000000000"

    with pytest.raises(InvalidFinancialValueError):
        SourceProvenance(source_type=SourceType.MANUAL, dedup_hash="too-short")
    with pytest.raises(InvalidFinancialValueError):
        SourceProvenance(source_type=SourceType.MANUAL, dedup_hash="z" * 64)
    with pytest.raises(InvalidFinancialValueError):
        SourceProvenance(source_type=SourceType.MANUAL, dedup_hash=("a" * 64) + "\n")
    with pytest.raises(InvalidFinancialValueError):
        SourceProvenance(
            source_type=SourceType.GROWW_CSV,
            dedup_hash="a" * 64,
            import_record_id=uuid4(),
            import_id=None,
        )
    for bad_age, bad_thresh in ((True, 60), (False, 60), (1.5, 60), ("10", 60), (10, True), (10, 60.0), (10, "60")):
        with pytest.raises(InvalidFinancialValueError):
            DataFreshness(
                status=FreshnessStatus.FRESH,
                age_seconds=bad_age,  # type: ignore[arg-type]
                threshold_seconds=bad_thresh,  # type: ignore[arg-type]
            )


def test_preview_sha256_deterministic_and_sensitive_to_state_drift() -> None:
    base_kwargs = {
        "corporate_action_id": uuid4(),
        "corporate_action_event_version": 1,
        "corporate_action_updated_at": datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc),
        "event_status": "verified",
        "action_type": "BONUS",
        "ex_date": date(2026, 12, 28),
        "record_date": date(2026, 12, 28),
        "allotment_date": date(2026, 12, 30),
        "ratio_numerator": Decimal("1"),
        "ratio_denominator": Decimal("1"),
        "cost_allocation_ratio": None,
        "cash_per_unit": None,
        "issue_price_per_unit": None,
        "currency": None,
        "target_instrument_id": None,
        "cash_in_lieu_policy": "book_cash",
        "user_id": uuid4(),
        "portfolio_id": uuid4(),
        "account_id": uuid4(),
        "eligible_quantity": Decimal("100"),
        "eligible_cost_basis_base": Decimal("50000.00"),
        "affecting_txn_count": 2,
        "last_affecting_txn_id": uuid4(),
        "last_affecting_sequence_no": 2,
        "quantity_scale": 0,
        "allows_fractional": False,
        "cost_basis_method": "weighted_average",
        "duplicate_check_status": "NO_MATCH",
        "matched_external_txn_id": None,
        "calculated_new_qty": Decimal("200"),
        "fractional_qty_residual": Decimal("0"),
        "cash_in_lieu_expected": None,
    }
    p1 = canonical_preview_payload(**base_kwargs)
    p2 = canonical_preview_payload(**base_kwargs)
    h1 = compute_preview_sha256(p1)
    assert h1 == compute_preview_sha256(p2)
    assert len(h1) == 64

    # Holding drift (100 -> 150) changes hash
    drifted_holding = {**base_kwargs, "eligible_quantity": Decimal("150"), "calculated_new_qty": Decimal("300")}
    assert compute_preview_sha256(canonical_preview_payload(**drifted_holding)) != h1

    # Global event_version drift (1 -> 2) changes hash
    drifted_event = {**base_kwargs, "corporate_action_event_version": 2}
    assert compute_preview_sha256(canonical_preview_payload(**drifted_event)) != h1


def test_accounting_error_http_status_codes() -> None:
    assert DuplicateTransactionError("dup").status_code == 409
    assert StaleCorporateActionPreviewError("stale").status_code == 409
    assert CurrencyMismatchError("inr/usd").status_code == 422
