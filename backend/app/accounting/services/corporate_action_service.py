"""Corporate Actions lifecycle, locking, preview integrity, and atomic ledger integration."""

from __future__ import annotations

import hashlib
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.accounting.decimal_ctx import (
    CALC_CONTEXT,
    FIAT_QUANT,
    PRICE_QUANT,
    QTY_QUANT,
    RATIO_QUANT,
    format_exact_decimal,
    quantize_fiat,
    quantize_price,
    quantize_qty,
    quantize_rate,
    round_half_even_6,
)
from app.accounting.errors import (
    ConflictError,
    ImmutableRecordError,
    InvalidFinancialValueError,
    MissingPriceError,
    StaleCorporateActionPreviewError,
)
from app.accounting.preview import canonical_preview_payload, compute_preview_sha256
from app.accounting.repositories.containers import (
    AccountRepository,
    InstrumentRepository,
    PortfolioRepository,
)
from app.accounting.repositories.ledger import CorporateActionRepository, TransactionRepository
from app.accounting.schemas.corporate_actions import (
    AmendCorporateActionRequest,
    ApplyCorporateActionRequest,
    ApproveCorporateActionRequest,
    CorporateActionApplicationOutput,
    CorporateActionOutput,
    CreateCorporateActionRequest,
    PreviewCorporateActionRequest,
    ReverseCorporateActionRequest,
    SupersedeCorporateActionRequest,
)
from app.accounting.services.commands import (
    FeeInput,
    JournalLegInput,
    PostTransactionCommand,
    ReverseTransactionCommand,
)
from app.accounting.services.corporate_action_calc import (
    CorporateActionCalcResult,
    calculate_corporate_action,
)
from app.accounting.services.posting_service import PostingService
from app.accounting.services.projections import _apply_txn_to_state, _PosState, _TxnPositionEffect
from app.accounting.services.reversal_service import ReversalService
from app.accounting.services.validation import classify_integrity_error
from app.accounting.types import (
    CorporateActionAppStatus,
    CorporateActionEventStatus,
    CorporateActionType,
    DividendType,
    DuplicateCheckStatus,
    validate_iso_currency,
)
from app.core.audit import append_audit_event
from app.core.exceptions import NotFoundError
from app.core.logging import redact_text
from app.db.models.accounting import (
    CorporateAction,
    CorporateActionApplication,
    DividendRecord,
    PortfolioValuation,
    PositionSnapshot,
    ReconciliationRecord,
    Transaction,
    TransactionEntry,
)

_ZERO_FIAT = Decimal("0.000000")
_ZERO_QTY = Decimal("0.000000000000")
_VALID_CA_SOURCES = frozenset({"provider_feed", "exchange_filing", "manual", "cas_inferred"})

_CA_DUP_TXN_TYPES: dict[CorporateActionType, tuple[str, ...]] = {
    CorporateActionType.SPLIT: ("SPLIT",),
    CorporateActionType.REVERSE_SPLIT: ("SPLIT",),
    CorporateActionType.BONUS: ("BONUS",),
    CorporateActionType.DIVIDEND: ("DIVIDEND",),
    CorporateActionType.DIVIDEND_REINVEST: ("DIVIDEND", "REINVESTMENT"),
    CorporateActionType.MERGER: ("MERGER",),
    CorporateActionType.DEMERGER: ("MERGER",),
    CorporateActionType.RIGHTS_ISSUE: ("BUY",),
}


def _fmt_opt(val: Decimal | None, quant: Decimal) -> str | None:
    return format_exact_decimal(val, quant) if val is not None else None


def _to_event_output(ca: CorporateAction) -> CorporateActionOutput:
    return CorporateActionOutput(
        id=ca.id,
        instrument_id=ca.instrument_id,
        target_instrument_id=ca.target_instrument_id,
        action_type=ca.action_type,
        announcement_date=ca.announcement_date,
        ex_date=ca.ex_date,
        record_date=ca.record_date,
        allotment_date=ca.allotment_date,
        pay_date=ca.pay_date,
        ratio_numerator=_fmt_opt(ca.ratio_numerator, RATIO_QUANT),
        ratio_denominator=_fmt_opt(ca.ratio_denominator, RATIO_QUANT),
        cost_allocation_ratio=_fmt_opt(ca.cost_allocation_ratio, RATIO_QUANT),
        cash_per_unit=_fmt_opt(ca.cash_per_unit, PRICE_QUANT),
        currency=ca.currency,
        issue_price_per_unit=_fmt_opt(ca.issue_price_per_unit, PRICE_QUANT),
        cash_in_lieu_policy=ca.cash_in_lieu_policy,
        source_type=ca.source_type,
        external_event_key=ca.external_event_key,
        event_status=ca.event_status,
        event_version=ca.event_version,
        notes=ca.notes,
        created_at=ca.created_at,
        updated_at=ca.updated_at,
    )


def _to_app_output(
    app: CorporateActionApplication, *, generated_txn_ids: list[UUID] | None = None
) -> CorporateActionApplicationOutput:
    return CorporateActionApplicationOutput(
        id=app.id,
        corporate_action_id=app.corporate_action_id,
        portfolio_id=app.portfolio_id,
        account_id=app.account_id,
        application_seq=app.application_seq,
        idempotency_key=app.idempotency_key,
        application_status=app.application_status,
        eligible_quantity=_fmt_opt(app.eligible_quantity, QTY_QUANT),
        calculated_new_qty=_fmt_opt(app.calculated_new_qty, QTY_QUANT),
        fractional_qty_residual=_fmt_opt(app.fractional_qty_residual, QTY_QUANT),
        cash_in_lieu_expected=_fmt_opt(app.cash_in_lieu_expected, FIAT_QUANT),
        duplicate_check_status=app.duplicate_check_status,
        matched_external_txn_id=app.matched_external_txn_id,
        preview_sha256=app.preview_sha256,
        corporate_action_event_version=app.corporate_action_event_version,
        corporate_action_updated_at=app.corporate_action_updated_at,
        approved_by_user_id=app.approved_by_user_id,
        approved_at=app.approved_at,
        applied_at=app.applied_at,
        attempt_count=app.attempt_count,
        last_error_summary=app.last_error_summary,
        reversal_correlation_id=app.reversal_correlation_id,
        reversal_txn_id=app.reversal_txn_id,
        reversed_at=app.reversed_at,
        generated_transaction_ids=generated_txn_ids or [],
        created_at=app.created_at,
        updated_at=app.updated_at,
    )


def _validate_event_dates(
    *,
    announcement_date: date | None,
    ex_date: date,
    record_date: date | None,
    allotment_date: date | None,
    pay_date: date | None,
) -> None:
    if announcement_date is not None and announcement_date > ex_date:
        raise InvalidFinancialValueError("announcement_date cannot be after ex_date.")
    if record_date is not None and record_date < ex_date:
        raise InvalidFinancialValueError("record_date cannot be before ex_date.")
    if allotment_date is not None and allotment_date < ex_date:
        raise InvalidFinancialValueError("allotment_date cannot be before ex_date.")
    if pay_date is not None and pay_date < ex_date:
        raise InvalidFinancialValueError("pay_date cannot be before ex_date.")


class CorporateActionEventService:
    """Manages global ``CorporateAction`` events (create, read, amend, supersede)."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._ca_repo = CorporateActionRepository(db)
        self._inst_repo = InstrumentRepository(db)

    async def create_event(
        self, *, user_id: UUID, req: CreateCorporateActionRequest
    ) -> CorporateActionOutput:
        src = req.source_type.strip().lower()
        if src not in _VALID_CA_SOURCES:
            raise InvalidFinancialValueError(
                f"Invalid source_type {src!r}. Allowed: {sorted(_VALID_CA_SOURCES)}."
            )
        if req.cash_in_lieu_policy not in ("book_cash", "flag_manual_review"):
            raise InvalidFinancialValueError(
                f"Invalid cash_in_lieu_policy {req.cash_in_lieu_policy!r}."
            )
        _validate_event_dates(
            announcement_date=req.announcement_date,
            ex_date=req.ex_date,
            record_date=req.record_date,
            allotment_date=req.allotment_date,
            pay_date=req.pay_date,
        )

        inst = await self._inst_repo.get_by_id(instrument_id=req.instrument_id)
        if inst is None or not inst.is_active:
            raise NotFoundError("Instrument not found or inactive.")

        if req.target_instrument_id is not None:
            tgt = await self._inst_repo.get_by_id(instrument_id=req.target_instrument_id)
            if tgt is None or not tgt.is_active:
                raise NotFoundError("Target instrument not found or inactive.")

        ccy = (
            validate_iso_currency(req.currency, field_name="currency")
            if req.currency is not None
            else None
        )

        # Dry-run parameter validation via pure calculator (using sample qty=100).
        calculate_corporate_action(
            action_type=req.action_type,
            eligible_quantity=Decimal("100"),
            eligible_cost_basis_base=Decimal("1000"),
            quantity_scale=inst.quantity_scale,
            allows_fractional=inst.allows_fractional,
            ratio_numerator=req.ratio_numerator,
            ratio_denominator=req.ratio_denominator,
            cost_allocation_ratio=req.cost_allocation_ratio,
            cash_per_unit=req.cash_per_unit,
            issue_price_per_unit=req.issue_price_per_unit,
            target_instrument_id=req.target_instrument_id,
            cash_in_lieu_policy=req.cash_in_lieu_policy,
            reinvestment_price=Decimal("10")
            if req.action_type == CorporateActionType.DIVIDEND_REINVEST
            else None,
            ex_date=req.ex_date,
        )

        ca = CorporateAction(
            instrument_id=req.instrument_id,
            target_instrument_id=req.target_instrument_id,
            action_type=req.action_type.value,
            announcement_date=req.announcement_date,
            ex_date=req.ex_date,
            record_date=req.record_date,
            allotment_date=req.allotment_date,
            pay_date=req.pay_date,
            ratio_numerator=req.ratio_numerator,
            ratio_denominator=req.ratio_denominator,
            cost_allocation_ratio=req.cost_allocation_ratio,
            cash_per_unit=req.cash_per_unit,
            currency=ccy,
            issue_price_per_unit=req.issue_price_per_unit,
            cash_in_lieu_policy=req.cash_in_lieu_policy,
            source_type=src,
            external_event_key=req.external_event_key.strip(),
            event_status=req.event_status.value,
            event_version=1,
            notes=req.notes,
            metadata_json=dict(req.metadata),
        )
        try:
            await self._ca_repo.create_event(ca)
            await append_audit_event(
                self._db,
                event_type="corporate_action.created",
                actor_type="user",
                actor_id=user_id,
                resource_type="corporate_action",
                resource_id=str(ca.id),
                action_metadata={"action_type": ca.action_type, "ex_date": ca.ex_date.isoformat()},
            )
        except IntegrityError as exc:
            classify_integrity_error(exc)
        return _to_event_output(ca)

    async def get_event(self, *, corporate_action_id: UUID) -> CorporateActionOutput:
        ca = await self._ca_repo.get_event(corporate_action_id=corporate_action_id)
        if ca is None:
            raise NotFoundError("Corporate action event not found.")
        return _to_event_output(ca)

    async def list_events(
        self,
        *,
        instrument_id: UUID | None = None,
        action_type: str | None = None,
        event_status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[CorporateActionOutput], int]:
        rows, total = await self._ca_repo.list_events(
            instrument_id=instrument_id,
            action_type=action_type,
            event_status=event_status,
            limit=limit,
            offset=offset,
        )
        return [_to_event_output(r) for r in rows], total

    async def amend_event(
        self, *, user_id: UUID, corporate_action_id: UUID, req: AmendCorporateActionRequest
    ) -> CorporateActionOutput:
        """Acquire ``FOR UPDATE`` (never portfolio lock), block if APPLIED exists, bump version."""
        ca = await self._ca_repo.get_for_update(corporate_action_id=corporate_action_id)
        if ca is None:
            raise NotFoundError("Corporate action event not found.")

        if await self._ca_repo.has_applied_applications(corporate_action_id=ca.id):
            raise ConflictError(
                "Cannot amend corporate action after APPLIED applications exist; use supersede instead."
            )

        if req.target_instrument_id is not None:
            tgt = await self._inst_repo.get_by_id(instrument_id=req.target_instrument_id)
            if tgt is None or not tgt.is_active:
                raise NotFoundError("Target instrument not found or inactive.")
            ca.target_instrument_id = req.target_instrument_id
        if req.announcement_date is not None:
            ca.announcement_date = req.announcement_date
        if req.ex_date is not None:
            ca.ex_date = req.ex_date
        if req.record_date is not None:
            ca.record_date = req.record_date
        if req.allotment_date is not None:
            ca.allotment_date = req.allotment_date
        if req.pay_date is not None:
            ca.pay_date = req.pay_date
        if req.ratio_numerator is not None:
            ca.ratio_numerator = req.ratio_numerator
        if req.ratio_denominator is not None:
            ca.ratio_denominator = req.ratio_denominator
        if req.cost_allocation_ratio is not None:
            ca.cost_allocation_ratio = req.cost_allocation_ratio
        if req.cash_per_unit is not None:
            ca.cash_per_unit = req.cash_per_unit
        if req.currency is not None:
            ca.currency = validate_iso_currency(req.currency, field_name="currency")
        if req.issue_price_per_unit is not None:
            ca.issue_price_per_unit = req.issue_price_per_unit
        if req.cash_in_lieu_policy is not None:
            if req.cash_in_lieu_policy not in ("book_cash", "flag_manual_review"):
                raise InvalidFinancialValueError(
                    f"Invalid cash_in_lieu_policy {req.cash_in_lieu_policy!r}."
                )
            ca.cash_in_lieu_policy = req.cash_in_lieu_policy
        if req.event_status is not None:
            ca.event_status = req.event_status.value
        if req.notes is not None:
            ca.notes = req.notes

        _validate_event_dates(
            announcement_date=ca.announcement_date,
            ex_date=ca.ex_date,
            record_date=ca.record_date,
            allotment_date=ca.allotment_date,
            pay_date=ca.pay_date,
        )

        # Re-validate action-specific parameters after amendment so invalid ratios/prices fail fast.
        calculate_corporate_action(
            action_type=CorporateActionType(ca.action_type),
            eligible_quantity=Decimal("1"),
            eligible_cost_basis_base=Decimal("100"),
            quantity_scale=12,
            allows_fractional=True,
            cash_in_lieu_policy=ca.cash_in_lieu_policy,
            ratio_numerator=ca.ratio_numerator,
            ratio_denominator=ca.ratio_denominator,
            cost_allocation_ratio=ca.cost_allocation_ratio,
            cash_per_unit=ca.cash_per_unit,
            issue_price_per_unit=ca.issue_price_per_unit,
            target_instrument_id=ca.target_instrument_id,
            reinvestment_price=(
                Decimal("100")
                if ca.action_type == CorporateActionType.DIVIDEND_REINVEST.value
                else None
            ),
            subscribed_quantity=(
                Decimal("1")
                if ca.action_type == CorporateActionType.RIGHTS_ISSUE.value
                else None
            ),
            ex_date=ca.ex_date,
        )

        try:
            await self._ca_repo.flush()
            await self._db.refresh(ca)
            await append_audit_event(
                self._db,
                event_type="corporate_action.amended",
                actor_type="user",
                actor_id=user_id,
                resource_type="corporate_action",
                resource_id=str(ca.id),
                action_metadata={"event_version": ca.event_version},
            )
        except IntegrityError as exc:
            classify_integrity_error(exc)
        return _to_event_output(ca)

    async def supersede_event(
        self,
        *,
        user_id: UUID,
        corporate_action_id: UUID,
        req: SupersedeCorporateActionRequest,
    ) -> tuple[CorporateActionOutput, CorporateActionOutput]:
        old = await self._ca_repo.get_for_update(corporate_action_id=corporate_action_id)
        if old is None:
            raise NotFoundError("Corporate action event not found.")
        old.event_status = CorporateActionEventStatus.SUPERSEDED.value
        await self._ca_repo.flush()
        await self._db.refresh(old)

        new_req = req.replacement.model_copy(
            update={"metadata": {**req.replacement.metadata, "supersedes_event_id": str(old.id)}}
        )
        new_event = await self.create_event(user_id=user_id, req=new_req)
        await append_audit_event(
            self._db,
            event_type="corporate_action.superseded",
            actor_type="user",
            actor_id=user_id,
            resource_type="corporate_action",
            resource_id=str(old.id),
            action_metadata={"replacement_event_id": str(new_event.id)},
        )
        return _to_event_output(old), new_event


class CorporateActionApplicationService:
    """Per-account corporate action preview, approval, atomic apply, failure, retry, and reversal."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._portfolio_repo = PortfolioRepository(db)
        self._account_repo = AccountRepository(db)
        self._inst_repo = InstrumentRepository(db)
        self._txn_repo = TransactionRepository(db)
        self._ca_repo = CorporateActionRepository(db)

    async def _lock_event_and_portfolio(
        self, *, user_id: UUID, portfolio_id: UUID, corporate_action_id: UUID
    ) -> tuple[CorporateAction, Any]:
        """Strict global lock order: 1) corporate_actions FOR SHARE, 2) portfolio advisory lock."""
        ca = await self._ca_repo.get_for_share(corporate_action_id=corporate_action_id)
        if ca is None:
            raise NotFoundError("Corporate action event not found.")
        portfolio = await self._portfolio_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")
        await self._portfolio_repo.acquire_portfolio_lock(portfolio_id=portfolio.id)
        return ca, portfolio

    async def _compute_eligibility_before_ex(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        account_id: UUID,
        instrument_id: UUID,
        ex_date: date,
    ) -> tuple[Decimal, Decimal, Decimal, int, UUID | None, int | None]:
        txns = await self._txn_repo.list_instrument_activity_before_date(
            user_id=user_id,
            portfolio_id=portfolio_id,
            account_id=account_id,
            instrument_id=instrument_id,
            before_date=ex_date,
        )
        state = _PosState(
            qty=_ZERO_QTY,
            cost_native=_ZERO_FIAT,
            cost_base=_ZERO_FIAT,
            realized_pnl_base=_ZERO_FIAT,
            dividends_base=_ZERO_FIAT,
        )
        effects_by_txn_id: dict[UUID, _TxnPositionEffect] = {}
        window_ids = {t.id for t in txns}
        cancelled: set[UUID] = set()
        for t in txns:
            if t.is_reversal and t.reverses_txn_id is not None and t.reverses_txn_id in window_ids:
                cancelled.add(t.id)
                cancelled.add(t.reverses_txn_id)

        for t in txns:
            if t.id not in cancelled:
                entries = await self._txn_repo.list_entries(transaction_id=t.id)
                _apply_txn_to_state(
                    state=state,
                    t=t,
                    t_entries=entries,
                    instrument_id=instrument_id,
                    effects_by_txn_id=effects_by_txn_id,
                )

        last_txn = txns[-1] if txns else None
        return (
            state.qty,
            state.cost_native,
            state.cost_base,
            len(txns),
            last_txn.id if last_txn is not None else None,
            last_txn.sequence_no if last_txn is not None else None,
        )

    async def _build_live_preview(
        self,
        *,
        ca: CorporateAction,
        user_id: UUID,
        portfolio_id: UUID,
        portfolio_base_currency: str,
        cost_basis_method: str,
        account_id: UUID,
        tax_withheld: Decimal = _ZERO_FIAT,
        reinvestment_price: Decimal | None = None,
        subscribed_quantity: Decimal | None = None,
        new_identifier_type: str | None = None,
        new_identifier_value: str | None = None,
    ) -> tuple[dict[str, Any], str, CorporateActionCalcResult, str, UUID | None]:
        inst = await self._inst_repo.get_by_id(instrument_id=ca.instrument_id)
        if inst is None:
            raise NotFoundError("Corporate action instrument not found.")

        action_enum = CorporateActionType(ca.action_type)
        if action_enum in (CorporateActionType.SYMBOL_CHANGE, CorporateActionType.ISIN_CHANGE):
            if new_identifier_value is None or not new_identifier_value.strip():
                raise InvalidFinancialValueError(
                    "new_identifier_value is required for symbol/ISIN change corporate actions."
                )

        resolved_fx: Decimal | None = None
        resolved_reinv_fx: Decimal | None = None
        eff_date = ca.allotment_date or ca.pay_date or ca.ex_date
        if action_enum in (CorporateActionType.DIVIDEND, CorporateActionType.DIVIDEND_REINVEST):
            div_ccy = ca.currency or inst.currency
            pay_date = ca.pay_date or ca.ex_date
            if div_ccy == portfolio_base_currency:
                resolved_fx = Decimal("1.0000000000")
            else:
                fx_row = await self._ca_repo.get_fx_rate(
                    base_currency=div_ccy,
                    quote_currency=portfolio_base_currency,
                    on_or_before=pay_date,
                )
                if fx_row is None:
                    raise MissingPriceError(
                        f"Missing verified FX rate {div_ccy}/{portfolio_base_currency} on or before {pay_date}."
                    )
                resolved_fx = quantize_rate(fx_row.rate)
            if action_enum == CorporateActionType.DIVIDEND_REINVEST:
                if inst.currency == div_ccy:
                    resolved_reinv_fx = resolved_fx
                elif inst.currency == portfolio_base_currency:
                    resolved_reinv_fx = Decimal("1.0000000000")
                else:
                    rfx_row = await self._ca_repo.get_fx_rate(
                        base_currency=inst.currency,
                        quote_currency=portfolio_base_currency,
                        on_or_before=pay_date,
                    )
                    if rfx_row is None:
                        raise MissingPriceError(
                            f"Missing verified FX rate {inst.currency}/{portfolio_base_currency} on or before {pay_date}."
                        )
                    resolved_reinv_fx = quantize_rate(rfx_row.rate)
        elif action_enum in (CorporateActionType.MERGER, CorporateActionType.DEMERGER):
            tgt = await self._inst_repo.get_by_id(instrument_id=ca.target_instrument_id)  # type: ignore[arg-type]
            if tgt is None:
                raise NotFoundError("Target instrument not found.")
            if tgt.currency == portfolio_base_currency:
                resolved_reinv_fx = Decimal("1.0000000000")
            else:
                tfx_row = await self._ca_repo.get_fx_rate(
                    base_currency=tgt.currency,
                    quote_currency=portfolio_base_currency,
                    on_or_before=eff_date,
                )
                if tfx_row is None:
                    raise MissingPriceError(
                        f"Missing verified FX rate {tgt.currency}/{portfolio_base_currency} on or before {eff_date}."
                    )
                resolved_reinv_fx = quantize_rate(tfx_row.rate)
            cash_ccy = ca.currency or (tgt.currency if action_enum == CorporateActionType.DEMERGER else inst.currency)
            if cash_ccy == portfolio_base_currency:
                resolved_fx = Decimal("1.0000000000")
            else:
                cfx_row = await self._ca_repo.get_fx_rate(
                    base_currency=cash_ccy,
                    quote_currency=portfolio_base_currency,
                    on_or_before=eff_date,
                )
                if cfx_row is None:
                    raise MissingPriceError(
                        f"Missing verified FX rate {cash_ccy}/{portfolio_base_currency} on or before {eff_date}."
                    )
                resolved_fx = quantize_rate(cfx_row.rate)
        elif action_enum == CorporateActionType.RIGHTS_ISSUE:
            sub_ccy = ca.currency or inst.currency
            if sub_ccy == portfolio_base_currency:
                resolved_fx = Decimal("1.0000000000")
            else:
                sfx_row = await self._ca_repo.get_fx_rate(
                    base_currency=sub_ccy,
                    quote_currency=portfolio_base_currency,
                    on_or_before=eff_date,
                )
                if sfx_row is None:
                    raise MissingPriceError(
                        f"Missing verified FX rate {sub_ccy}/{portfolio_base_currency} on or before {eff_date}."
                    )
                resolved_fx = quantize_rate(sfx_row.rate)
            if inst.currency == sub_ccy:
                resolved_reinv_fx = resolved_fx
            elif inst.currency == portfolio_base_currency:
                resolved_reinv_fx = Decimal("1.0000000000")
            else:
                ifx_row = await self._ca_repo.get_fx_rate(
                    base_currency=inst.currency,
                    quote_currency=portfolio_base_currency,
                    on_or_before=eff_date,
                )
                if ifx_row is None:
                    raise MissingPriceError(
                        f"Missing verified FX rate {inst.currency}/{portfolio_base_currency} on or before {eff_date}."
                    )
                resolved_reinv_fx = quantize_rate(ifx_row.rate)
        elif action_enum in (
            CorporateActionType.SPLIT,
            CorporateActionType.REVERSE_SPLIT,
            CorporateActionType.BONUS,
        ):
            cil_ccy = ca.currency or inst.currency
            if cil_ccy == portfolio_base_currency:
                resolved_fx = Decimal("1.0000000000")
            elif ca.cash_in_lieu_policy == "book_cash" and ca.cash_per_unit is not None and ca.cash_per_unit > _ZERO_FIAT:
                cfx_row = await self._ca_repo.get_fx_rate(
                    base_currency=cil_ccy,
                    quote_currency=portfolio_base_currency,
                    on_or_before=eff_date,
                )
                if cfx_row is None:
                    raise MissingPriceError(
                        f"Missing verified FX rate {cil_ccy}/{portfolio_base_currency} on or before {eff_date}."
                    )
                resolved_fx = quantize_rate(cfx_row.rate)
        elif action_enum == CorporateActionType.RIGHTS_ISSUE:
            sub_ccy = ca.currency or inst.currency
            if sub_ccy == portfolio_base_currency:
                resolved_fx = Decimal("1.0000000000")
            else:
                sfx_row = await self._ca_repo.get_fx_rate(
                    base_currency=sub_ccy,
                    quote_currency=portfolio_base_currency,
                    on_or_before=eff_date,
                )
                if sfx_row is None:
                    raise MissingPriceError(
                        f"Missing verified FX rate {sub_ccy}/{portfolio_base_currency} on or before {eff_date}."
                    )
                resolved_fx = quantize_rate(sfx_row.rate)
            if inst.currency == sub_ccy:
                resolved_reinv_fx = resolved_fx
            elif inst.currency == portfolio_base_currency:
                resolved_reinv_fx = Decimal("1.0000000000")
            else:
                ifx_row = await self._ca_repo.get_fx_rate(
                    base_currency=inst.currency,
                    quote_currency=portfolio_base_currency,
                    on_or_before=eff_date,
                )
                if ifx_row is None:
                    raise MissingPriceError(
                        f"Missing verified FX rate {inst.currency}/{portfolio_base_currency} on or before {eff_date}."
                    )
                resolved_reinv_fx = quantize_rate(ifx_row.rate)

        (
            elig_qty,
            elig_cost_native,
            elig_cost_base,
            affecting_cnt,
            last_txn_id,
            last_seq_no,
        ) = await self._compute_eligibility_before_ex(
            user_id=user_id,
            portfolio_id=portfolio_id,
            account_id=account_id,
            instrument_id=ca.instrument_id,
            ex_date=ca.ex_date,
        )

        calc = calculate_corporate_action(
            action_type=action_enum,
            eligible_quantity=elig_qty,
            eligible_cost_basis_base=elig_cost_base,
            eligible_cost_basis_native=elig_cost_native,
            quantity_scale=inst.quantity_scale,
            allows_fractional=inst.allows_fractional,
            ratio_numerator=ca.ratio_numerator,
            ratio_denominator=ca.ratio_denominator,
            cost_allocation_ratio=ca.cost_allocation_ratio,
            cash_per_unit=ca.cash_per_unit,
            issue_price_per_unit=ca.issue_price_per_unit,
            target_instrument_id=ca.target_instrument_id,
            cash_in_lieu_policy=ca.cash_in_lieu_policy,
            tax_withheld=tax_withheld,
            reinvestment_price=reinvestment_price,
            subscribed_quantity=subscribed_quantity,
            ex_date=ca.ex_date,
            dividend_fx_to_base=resolved_fx if resolved_fx is not None else Decimal("1"),
            reinvestment_fx_to_base=(
                resolved_reinv_fx if resolved_reinv_fx is not None else Decimal("1")
            ),
            same_currency_reinvestment=((ca.currency or inst.currency) == inst.currency),
        )

        if (
            elig_qty > _ZERO_QTY
            and action_enum in (
                CorporateActionType.SPLIT,
                CorporateActionType.REVERSE_SPLIT,
                CorporateActionType.MERGER,
                CorporateActionType.DEMERGER,
            )
            and (calc.calculated_new_qty or _ZERO_QTY) <= _ZERO_QTY
            and not (
                ca.cash_in_lieu_policy == "book_cash"
                and (calc.fractional_qty_residual or _ZERO_QTY) > _ZERO_QTY
                and calc.cash_in_lieu_expected is not None
                and calc.cash_in_lieu_expected > _ZERO_FIAT
            )
        ):
            raise InvalidFinancialValueError(
                "Resulting whole-share quantity is 0; provide cash_per_unit with book_cash policy to settle fractional entitlement."
            )

        dup_status = DuplicateCheckStatus.NO_MATCH.value
        matched_txn_id: UUID | None = None
        if action_enum in _CA_DUP_TXN_TYPES:
            matches = await self._txn_repo.find_external_ca_matches(
                user_id=user_id,
                portfolio_id=portfolio_id,
                account_id=account_id,
                instrument_id=ca.instrument_id,
                txn_types=_CA_DUP_TXN_TYPES[action_enum],
                ex_date=ca.ex_date,
            )
            if matches:
                exact_matches: list[UUID] = []
                for cand in matches:
                    if await self._is_exact_external_ca_match(
                        action=action_enum,
                        cand=cand,
                        instrument_id=ca.instrument_id,
                        target_instrument_id=ca.target_instrument_id,
                        expected_currency=ca.currency or inst.currency,
                        instrument_currency=inst.currency,
                        issue_price_per_unit=ca.issue_price_per_unit,
                        sub_fx_to_base=resolved_fx if resolved_fx is not None else Decimal("1"),
                        inst_fx_to_base=(
                            resolved_reinv_fx if resolved_reinv_fx is not None else Decimal("1")
                        ),
                        calc=calc,
                    ):
                        exact_matches.append(cand.id)
                if len(matches) == 1 and len(exact_matches) == 1:
                    dup_status = DuplicateCheckStatus.MATCHED_EXTERNAL_TXN.value
                    matched_txn_id = exact_matches[0]
                else:
                    dup_status = DuplicateCheckStatus.AMBIGUOUS_REVIEW.value
                    matched_txn_id = matches[0].id if len(matches) == 1 else None

        payload = canonical_preview_payload(
            corporate_action_id=ca.id,
            corporate_action_event_version=ca.event_version,
            corporate_action_updated_at=ca.updated_at,
            event_status=ca.event_status,
            action_type=ca.action_type,
            ex_date=ca.ex_date,
            record_date=ca.record_date,
            allotment_date=ca.allotment_date,
            ratio_numerator=ca.ratio_numerator,
            ratio_denominator=ca.ratio_denominator,
            cost_allocation_ratio=ca.cost_allocation_ratio,
            cash_per_unit=ca.cash_per_unit,
            issue_price_per_unit=ca.issue_price_per_unit,
            currency=ca.currency,
            target_instrument_id=ca.target_instrument_id,
            cash_in_lieu_policy=ca.cash_in_lieu_policy,
            user_id=user_id,
            portfolio_id=portfolio_id,
            account_id=account_id,
            eligible_quantity=calc.eligible_quantity,
            eligible_cost_basis_base=calc.eligible_cost_basis_base,
            affecting_txn_count=affecting_cnt,
            last_affecting_txn_id=last_txn_id,
            last_affecting_sequence_no=last_seq_no,
            quantity_scale=inst.quantity_scale,
            allows_fractional=inst.allows_fractional,
            cost_basis_method=cost_basis_method,
            duplicate_check_status=dup_status,
            matched_external_txn_id=matched_txn_id,
            calculated_new_qty=calc.calculated_new_qty,
            fractional_qty_residual=calc.fractional_qty_residual,
            cash_in_lieu_expected=calc.cash_in_lieu_expected,
        )
        payload["execution_inputs"] = {
            "tax_withheld": format_exact_decimal(quantize_fiat(tax_withheld), FIAT_QUANT),
            "reinvestment_price": _fmt_opt(
                quantize_price(reinvestment_price) if reinvestment_price is not None else None,
                PRICE_QUANT,
            ),
            "subscribed_quantity": _fmt_opt(
                quantize_qty(subscribed_quantity) if subscribed_quantity is not None else None,
                QTY_QUANT,
            ),
            "new_identifier_type": new_identifier_type.strip() if new_identifier_type else None,
            "new_identifier_value": new_identifier_value.strip() if new_identifier_value else None,
            "fx_rate_to_base": _fmt_opt(resolved_fx, RATIO_QUANT),
            "reinvestment_fx_rate_to_base": _fmt_opt(resolved_reinv_fx, RATIO_QUANT),
        }
        preview_hash = compute_preview_sha256(payload)
        return payload, preview_hash, calc, dup_status, matched_txn_id

    async def _is_exact_external_ca_match(
        self,
        *,
        action: CorporateActionType,
        cand: Any,
        instrument_id: UUID,
        target_instrument_id: UUID | None,
        expected_currency: str,
        instrument_currency: str = "",
        issue_price_per_unit: Decimal | None,
        sub_fx_to_base: Decimal = Decimal("1"),
        inst_fx_to_base: Decimal = Decimal("1"),
        calc: CorporateActionCalcResult,
    ) -> bool:
        qty_tol = Decimal("0.001")
        amt_tol = Decimal("1.00")
        if action in (CorporateActionType.DIVIDEND, CorporateActionType.DIVIDEND_REINVEST):
            if cand.currency != expected_currency:
                return False
            if calc.tax_withheld > _ZERO_FIAT:
                return (
                    abs(cand.net_amount - calc.net_cash_amount) <= amt_tol
                    and abs(cand.gross_amount - calc.gross_cash_amount) <= amt_tol
                )
            return abs(cand.gross_amount - calc.gross_cash_amount) <= amt_tol

        entries = await self._txn_repo.list_entries(transaction_id=cand.id)
        if action in (CorporateActionType.SPLIT, CorporateActionType.REVERSE_SPLIT):
            debit_qty = sum(
                (
                    e.quantity or _ZERO_QTY
                    for e in entries
                    if e.entry_account_type == "ASSET_POSITION"
                    and e.direction == "DEBIT"
                    and e.instrument_id == instrument_id
                ),
                _ZERO_QTY,
            )
            return abs(debit_qty - (calc.calculated_new_qty or _ZERO_QTY)) <= qty_tol

        if action == CorporateActionType.BONUS:
            debit_qty = sum(
                (
                    e.quantity or _ZERO_QTY
                    for e in entries
                    if e.entry_account_type == "ASSET_POSITION"
                    and e.direction == "DEBIT"
                    and e.instrument_id == instrument_id
                ),
                _ZERO_QTY,
            )
            bonus_delta = (calc.calculated_new_qty or _ZERO_QTY) - calc.eligible_quantity
            return (
                abs(debit_qty - (calc.calculated_new_qty or _ZERO_QTY)) <= qty_tol
                or abs(debit_qty - bonus_delta) <= qty_tol
            )

        if action in (CorporateActionType.MERGER, CorporateActionType.DEMERGER):
            tgt_id = target_instrument_id or instrument_id
            debit_qty = sum(
                (
                    e.quantity or _ZERO_QTY
                    for e in entries
                    if e.entry_account_type == "ASSET_POSITION"
                    and e.direction == "DEBIT"
                    and e.instrument_id == tgt_id
                ),
                _ZERO_QTY,
            )
            return abs(debit_qty - (calc.calculated_new_qty or _ZERO_QTY)) <= qty_tol

        if action == CorporateActionType.RIGHTS_ISSUE:
            if not calc.reinvested_units or calc.reinvested_units <= _ZERO_QTY:
                return False
            asset_debits = [
                e
                for e in entries
                if e.entry_account_type == "ASSET_POSITION"
                and e.direction == "DEBIT"
                and e.instrument_id == instrument_id
            ]
            debit_qty = sum((e.quantity or _ZERO_QTY for e in asset_debits), _ZERO_QTY)
            if abs(debit_qty - calc.reinvested_units) > qty_tol:
                return False
            cash_credits = [
                e for e in entries if e.entry_account_type == "CASH" and e.direction == "CREDIT"
            ]
            if cash_credits:
                if any(e.currency != expected_currency for e in cash_credits):
                    return False
                cash_amt = sum((e.amount for e in cash_credits), _ZERO_FIAT)
                if abs(cash_amt - calc.net_cash_amount) > amt_tol:
                    return False
            elif cand.currency != expected_currency or abs(cand.net_amount - calc.net_cash_amount) > amt_tol:
                return False
            if issue_price_per_unit is not None:
                same_ccy = expected_currency == instrument_currency
                expected_inst_price = (
                    issue_price_per_unit
                    if same_ccy
                    else quantize_price(
                        CALC_CONTEXT.divide(
                            CALC_CONTEXT.multiply(issue_price_per_unit, sub_fx_to_base),
                            inst_fx_to_base,
                        )
                    )
                )
                price_tol = (
                    amt_tol
                    if same_ccy
                    else max(
                        Decimal("0.01"),
                        quantize_price(
                            CALC_CONTEXT.divide(
                                CALC_CONTEXT.multiply(amt_tol, sub_fx_to_base),
                                inst_fx_to_base,
                            )
                        ),
                    )
                )
                if any(
                    e.unit_price is not None and abs(e.unit_price - expected_inst_price) > price_tol
                    for e in asset_debits
                ):
                    return False
            return True

        return False

    async def preview_application(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        corporate_action_id: UUID,
        req: PreviewCorporateActionRequest,
    ) -> CorporateActionApplicationOutput:
        ca, portfolio = await self._lock_event_and_portfolio(
            user_id=user_id, portfolio_id=portfolio_id, corporate_action_id=corporate_action_id
        )
        if ca.event_status in (
            CorporateActionEventStatus.CANCELLED.value,
            CorporateActionEventStatus.SUPERSEDED.value,
        ):
            raise ConflictError(f"Cannot preview {ca.event_status} corporate action.")

        acct = await self._account_repo.get_by_id(
            user_id=user_id, account_id=req.account_id, portfolio_id=portfolio.id
        )
        if acct is None:
            raise NotFoundError("Account not found in portfolio.")

        existing = await self._ca_repo.get_active_application(
            user_id=user_id, corporate_action_id=ca.id, account_id=acct.id
        )
        if existing is not None and existing.application_status in (
            CorporateActionAppStatus.APPLIED.value,
            CorporateActionAppStatus.APPROVED.value,
        ):
            raise ConflictError(
                f"Active corporate action application already exists in status {existing.application_status}."
            )

        payload, preview_hash, calc, dup_status, matched_txn_id = await self._build_live_preview(
            ca=ca,
            user_id=user_id,
            portfolio_id=portfolio.id,
            portfolio_base_currency=portfolio.base_currency,
            cost_basis_method=portfolio.cost_basis_method,
            account_id=acct.id,
            tax_withheld=quantize_fiat(req.tax_withheld),
            reinvestment_price=req.reinvestment_price,
            subscribed_quantity=req.subscribed_quantity,
            new_identifier_type=req.new_identifier_type,
            new_identifier_value=req.new_identifier_value,
        )

        if dup_status == DuplicateCheckStatus.MATCHED_EXTERNAL_TXN.value:
            status_val = CorporateActionAppStatus.SKIPPED_DUPLICATE.value
        elif calc.eligible_quantity <= _ZERO_QTY:
            status_val = CorporateActionAppStatus.SKIPPED_INELIGIBLE.value
        else:
            status_val = CorporateActionAppStatus.PREVIEWED.value

        if existing is not None:
            app = existing
            app.application_status = status_val
            app.eligible_quantity = calc.eligible_quantity
            app.calculated_new_qty = calc.calculated_new_qty
            app.fractional_qty_residual = calc.fractional_qty_residual
            app.cash_in_lieu_expected = calc.cash_in_lieu_expected
            app.duplicate_check_status = dup_status
            app.matched_external_txn_id = matched_txn_id
            app.preview_snapshot_json = payload
            app.preview_sha256 = preview_hash
            app.corporate_action_event_version = ca.event_version
            app.corporate_action_updated_at = ca.updated_at
        else:
            seq = await self._ca_repo.next_application_seq(
                corporate_action_id=ca.id, account_id=acct.id
            )
            idem_key = hashlib.sha256(
                f"{user_id}:{portfolio.id}:{acct.id}:{ca.id}:{seq}".encode("utf-8")
            ).hexdigest()
            app = CorporateActionApplication(
                corporate_action_id=ca.id,
                user_id=user_id,
                portfolio_id=portfolio.id,
                account_id=acct.id,
                application_seq=seq,
                idempotency_key=idem_key,
                application_status=status_val,
                eligible_quantity=calc.eligible_quantity,
                calculated_new_qty=calc.calculated_new_qty,
                fractional_qty_residual=calc.fractional_qty_residual,
                cash_in_lieu_expected=calc.cash_in_lieu_expected,
                duplicate_check_status=dup_status,
                matched_external_txn_id=matched_txn_id,
                preview_snapshot_json=payload,
                preview_sha256=preview_hash,
                corporate_action_event_version=ca.event_version,
                corporate_action_updated_at=ca.updated_at,
            )

        await self._ca_repo.save_application(app)
        await append_audit_event(
            self._db,
            event_type="corporate_action.previewed",
            actor_type="user",
            actor_id=user_id,
            resource_type="corporate_action_application",
            resource_id=str(app.id),
            action_metadata={
                "corporate_action_id": str(ca.id),
                "account_id": str(acct.id),
                "status": status_val,
                "event_version": ca.event_version,
            },
        )
        return _to_app_output(app)

    async def approve_application(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        application_id: UUID,
        req: ApproveCorporateActionRequest,
    ) -> CorporateActionApplicationOutput:
        app = await self._ca_repo.get_application_by_id(
            user_id=user_id, application_id=application_id, portfolio_id=portfolio_id
        )
        if app is None:
            raise NotFoundError("Corporate action application not found.")

        ca, portfolio = await self._lock_event_and_portfolio(
            user_id=user_id,
            portfolio_id=portfolio_id,
            corporate_action_id=app.corporate_action_id,
        )
        await self._db.refresh(app)
        if ca.event_status in (
            CorporateActionEventStatus.CANCELLED.value,
            CorporateActionEventStatus.SUPERSEDED.value,
        ):
            raise ConflictError(f"Cannot approve {ca.event_status} corporate action.")

        if app.application_status != CorporateActionAppStatus.PREVIEWED.value:
            raise ConflictError(
                f"Cannot approve application in status {app.application_status}; must be PREVIEWED."
            )

        exec_inputs = (app.preview_snapshot_json or {}).get("execution_inputs") or {}
        _payload, live_hash, _calc, _dup, _matched = await self._build_live_preview(
            ca=ca,
            user_id=user_id,
            portfolio_id=portfolio.id,
            portfolio_base_currency=portfolio.base_currency,
            cost_basis_method=portfolio.cost_basis_method,
            account_id=app.account_id,
            tax_withheld=Decimal(exec_inputs.get("tax_withheld", "0")),
            reinvestment_price=(
                Decimal(exec_inputs["reinvestment_price"])
                if exec_inputs.get("reinvestment_price") is not None
                else None
            ),
            subscribed_quantity=(
                Decimal(exec_inputs["subscribed_quantity"])
                if exec_inputs.get("subscribed_quantity") is not None
                else None
            ),
            new_identifier_type=exec_inputs.get("new_identifier_type"),
            new_identifier_value=exec_inputs.get("new_identifier_value"),
        )
        if (
            req.preview_sha256 != app.preview_sha256
            or app.preview_sha256 != live_hash
        ):
            await append_audit_event(
                self._db,
                event_type="corporate_action.preview_stale",
                actor_type="user",
                actor_id=user_id,
                resource_type="corporate_action_application",
                resource_id=str(app.id),
                action_metadata={"corporate_action_id": str(ca.id)},
            )
            raise StaleCorporateActionPreviewError(
                "Corporate action preview is stale; generate a fresh preview before approving."
            )

        app.application_status = CorporateActionAppStatus.APPROVED.value
        app.approved_by_user_id = user_id
        app.approved_at = datetime.now(timezone.utc)
        await self._ca_repo.save_application(app)
        await append_audit_event(
            self._db,
            event_type="corporate_action.approved",
            actor_type="user",
            actor_id=user_id,
            resource_type="corporate_action_application",
            resource_id=str(app.id),
            action_metadata={"corporate_action_id": str(ca.id), "event_version": ca.event_version},
        )
        return _to_app_output(app)

    async def apply_application(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        application_id: UUID,
        req: ApplyCorporateActionRequest,
    ) -> CorporateActionApplicationOutput:
        app = await self._ca_repo.get_application_by_id(
            user_id=user_id, application_id=application_id, portfolio_id=portfolio_id
        )
        if app is None:
            raise NotFoundError("Corporate action application not found.")

        ca, portfolio = await self._lock_event_and_portfolio(
            user_id=user_id,
            portfolio_id=portfolio_id,
            corporate_action_id=app.corporate_action_id,
        )
        await self._db.refresh(app)
        if ca.event_status in (
            CorporateActionEventStatus.CANCELLED.value,
            CorporateActionEventStatus.SUPERSEDED.value,
        ):
            raise ConflictError(f"Cannot apply {ca.event_status} corporate action.")

        if app.application_status == CorporateActionAppStatus.APPLIED.value:
            txns = await self._ca_repo.list_generated_transactions(
                user_id=user_id, portfolio_id=portfolio.id, application_id=app.id
            )
            return _to_app_output(app, generated_txn_ids=[t.id for t in txns])

        if app.application_status not in (
            CorporateActionAppStatus.APPROVED.value,
            CorporateActionAppStatus.FAILED.value,
        ):
            raise ConflictError(
                f"Cannot apply application in status {app.application_status}; must be APPROVED or FAILED."
            )

        exec_inputs = (app.preview_snapshot_json or {}).get("execution_inputs") or {}
        eff_tax = quantize_fiat(Decimal(exec_inputs.get("tax_withheld", "0")))
        eff_reinv_price = (
            quantize_price(Decimal(exec_inputs["reinvestment_price"]))
            if exec_inputs.get("reinvestment_price") is not None
            else None
        )
        eff_sub_qty = (
            quantize_qty(Decimal(exec_inputs["subscribed_quantity"]))
            if exec_inputs.get("subscribed_quantity") is not None
            else None
        )
        eff_id_type: str | None = exec_inputs.get("new_identifier_type")
        eff_id_value: str | None = exec_inputs.get("new_identifier_value")
        eff_fx_rate = (
            quantize_rate(Decimal(exec_inputs["fx_rate_to_base"]))
            if exec_inputs.get("fx_rate_to_base") is not None
            else None
        )
        eff_reinv_fx_rate = (
            quantize_rate(Decimal(exec_inputs["reinvestment_fx_rate_to_base"]))
            if exec_inputs.get("reinvestment_fx_rate_to_base") is not None
            else None
        )

        # Validate that any caller-supplied execution inputs match the approved snapshot.
        if req.tax_withheld is not None and quantize_fiat(req.tax_withheld) != eff_tax:
            raise StaleCorporateActionPreviewError(
                "Submitted tax_withheld does not match the approved preview."
            )
        if req.reinvestment_price is not None and quantize_price(req.reinvestment_price) != eff_reinv_price:
            raise StaleCorporateActionPreviewError(
                "Submitted reinvestment_price does not match the approved preview."
            )
        if req.subscribed_quantity is not None and quantize_qty(req.subscribed_quantity) != eff_sub_qty:
            raise StaleCorporateActionPreviewError(
                "Submitted subscribed_quantity does not match the approved preview."
            )
        if req.new_identifier_type is not None and req.new_identifier_type.strip() != eff_id_type:
            raise StaleCorporateActionPreviewError(
                "Submitted new_identifier_type does not match the approved preview."
            )
        if req.new_identifier_value is not None and req.new_identifier_value.strip() != eff_id_value:
            raise StaleCorporateActionPreviewError(
                "Submitted new_identifier_value does not match the approved preview."
            )

        _payload, live_hash, calc, dup_status, _matched = await self._build_live_preview(
            ca=ca,
            user_id=user_id,
            portfolio_id=portfolio.id,
            portfolio_base_currency=portfolio.base_currency,
            cost_basis_method=portfolio.cost_basis_method,
            account_id=app.account_id,
            tax_withheld=eff_tax,
            reinvestment_price=eff_reinv_price,
            subscribed_quantity=eff_sub_qty,
            new_identifier_type=eff_id_type,
            new_identifier_value=eff_id_value,
        )
        if (
            req.preview_sha256 != app.preview_sha256
            or app.preview_sha256 != live_hash
        ):
            raise StaleCorporateActionPreviewError(
                "Corporate action preview is stale; generate and approve a fresh preview."
            )
        if dup_status == DuplicateCheckStatus.MATCHED_EXTERNAL_TXN.value:
            raise ConflictError("Duplicate external transaction detected; cannot apply corporate action.")

        inst = await self._inst_repo.get_by_id(instrument_id=ca.instrument_id)
        if inst is None:
            raise NotFoundError("Instrument not found.")

        approved_req = ApplyCorporateActionRequest(
            preview_sha256=req.preview_sha256,
            tax_withheld=eff_tax,
            reinvestment_price=eff_reinv_price,
            subscribed_quantity=eff_sub_qty,
            new_identifier_type=eff_id_type,
            new_identifier_value=eff_id_value,
        )
        generated_ids = await self._execute_ledger_for_action(
            ca=ca,
            app=app,
            calc=calc,
            portfolio_base_currency=portfolio.base_currency,
            inst_currency=inst.currency,
            req=approved_req,
            approved_fx_rate_to_base=eff_fx_rate,
            approved_reinv_fx_rate_to_base=eff_reinv_fx_rate,
        )

        if calc.requires_manual_review and calc.fractional_qty_residual:
            await self._ca_repo.create_reconciliation_record(
                ReconciliationRecord(
                    user_id=user_id,
                    portfolio_id=portfolio.id,
                    account_id=app.account_id,
                    instrument_id=ca.instrument_id,
                    as_of_date=ca.ex_date,
                    reconciliation_scope="HOLDING_QTY",
                    source_side="manual_check",
                    ledger_value=calc.calculated_new_qty,
                    external_value=calc.calculated_new_qty + calc.fractional_qty_residual,
                    difference=-calc.fractional_qty_residual,
                    tolerance_used=_ZERO_QTY,
                    unit_or_currency="UNITS",
                    status="DISCREPANCY_OPEN",
                    resolution_notes=f"Fractional residual {calc.fractional_qty_residual} from CA {ca.id}",
                )
            )

        app.application_status = CorporateActionAppStatus.APPLIED.value
        app.applied_at = datetime.now(timezone.utc)
        app.last_error_summary = None
        await self._ca_repo.save_application(app)
        eff_date = ca.allotment_date or ca.pay_date or ca.ex_date
        await self._refresh_existing_valuation(
            user_id=user_id, portfolio_id=portfolio.id, valuation_date=eff_date
        )
        await append_audit_event(
            self._db,
            event_type="corporate_action.applied",
            actor_type="user",
            actor_id=user_id,
            resource_type="corporate_action_application",
            resource_id=str(app.id),
            action_metadata={
                "corporate_action_id": str(ca.id),
                "generated_txn_count": len(generated_ids),
            },
        )
        return _to_app_output(app, generated_txn_ids=generated_ids)

    async def mark_application_failed(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        application_id: UUID,
        error_summary: str,
    ) -> CorporateActionApplicationOutput:
        """Record an isolated failure on ``FAILED`` without touching ledger rows."""
        app = await self._ca_repo.get_application_by_id(
            user_id=user_id, application_id=application_id, portfolio_id=portfolio_id
        )
        if app is None:
            raise NotFoundError("Corporate action application not found.")
        await self._lock_event_and_portfolio(
            user_id=user_id,
            portfolio_id=portfolio_id,
            corporate_action_id=app.corporate_action_id,
        )
        await self._db.refresh(app)
        if app.application_status not in (
            CorporateActionAppStatus.APPROVED.value,
            CorporateActionAppStatus.FAILED.value,
        ):
            raise ConflictError(
                f"Cannot mark application in status {app.application_status} as FAILED."
            )
        app.application_status = CorporateActionAppStatus.FAILED.value
        app.attempt_count = int(app.attempt_count) + 1
        app.last_error_summary = redact_text(error_summary)[:500]
        await self._ca_repo.save_application(app)
        await append_audit_event(
            self._db,
            event_type="corporate_action.failed",
            actor_type="user",
            actor_id=user_id,
            resource_type="corporate_action_application",
            resource_id=str(app.id),
            action_metadata={"attempt_count": app.attempt_count},
        )
        return _to_app_output(app)

    async def _execute_ledger_for_action(
        self,
        *,
        ca: CorporateAction,
        app: CorporateActionApplication,
        calc: CorporateActionCalcResult,
        portfolio_base_currency: str,
        inst_currency: str,
        req: ApplyCorporateActionRequest,
        approved_fx_rate_to_base: Decimal | None = None,
        approved_reinv_fx_rate_to_base: Decimal | None = None,
    ) -> list[UUID]:
        posting = PostingService(self._db)
        action = CorporateActionType(ca.action_type)
        eff_date = ca.allotment_date or ca.pay_date or ca.ex_date
        eff_ts = datetime(eff_date.year, eff_date.month, eff_date.day, 12, 0, tzinfo=timezone.utc)
        corr_id = uuid4()
        generated: list[UUID] = []

        inst_hist_fx = (
            Decimal("1.0000000000")
            if inst_currency == portfolio_base_currency
            else (
                quantize_rate(CALC_CONTEXT.divide(calc.eligible_cost_basis_base, calc.eligible_cost_basis_native))
                if calc.eligible_cost_basis_native > _ZERO_FIAT
                else Decimal("1.0000000000")
            )
        )
        cil_ccy = ca.currency or inst_currency
        cil_fx = (
            approved_fx_rate_to_base
            if approved_fx_rate_to_base is not None
            else (Decimal("1.0000000000") if cil_ccy == portfolio_base_currency else inst_hist_fx)
        )

        if action in (CorporateActionType.SPLIT, CorporateActionType.REVERSE_SPLIT):
            book_cil = (
                ca.cash_in_lieu_policy == "book_cash"
                and calc.fractional_qty_residual > _ZERO_QTY
                and calc.cash_in_lieu_expected is not None
                and calc.cash_in_lieu_expected > _ZERO_FIAT
            )
            allot_qty = (
                quantize_qty((calc.calculated_new_qty or _ZERO_QTY) + calc.fractional_qty_residual)
                if book_cil
                else (calc.calculated_new_qty or _ZERO_QTY)
            )
            res = await posting.post_transaction(
                PostTransactionCommand(
                    user_id=app.user_id,
                    portfolio_id=app.portfolio_id,
                    account_id=app.account_id,
                    txn_type="SPLIT",
                    txn_subtype="forward_split" if action == CorporateActionType.SPLIT else "reverse_split",
                    trade_date=eff_date,
                    settlement_date=eff_date,
                    settlement_status="CONFIRMED",
                    effective_at=eff_ts,
                    currency=inst_currency,
                    fx_rate_to_base=inst_hist_fx,
                    gross_amount=calc.eligible_cost_basis_native,
                    net_amount=calc.eligible_cost_basis_native,
                    source_type="corporate_action",
                    corporate_action_id=ca.id,
                    corporate_action_application_id=app.id,
                    correlation_id=corr_id,
                    idempotency_key=f"ca:{app.id}:split",
                    legs=(
                        JournalLegInput(
                            "ASSET_POSITION", "CREDIT", calc.eligible_cost_basis_native, inst_currency,
                            fx_rate_to_base=inst_hist_fx,
                            instrument_id=ca.instrument_id, quantity=calc.eligible_quantity,
                        ),
                        JournalLegInput(
                            "ASSET_POSITION", "DEBIT", calc.retained_parent_cost_native, inst_currency,
                            fx_rate_to_base=inst_hist_fx,
                            instrument_id=ca.instrument_id, quantity=allot_qty,
                        ),
                    ),
                )
            )
            generated.append(res.transaction_id)
            if book_cil:
                cil_txn_id = await self._post_cash_in_lieu_sell(
                    posting=posting,
                    ca=ca,
                    app=app,
                    calc=calc,
                    asset_instrument_id=ca.instrument_id,
                    asset_currency=inst_currency,
                    asset_fx=inst_hist_fx,
                    cil_currency=cil_ccy,
                    cil_fx=cil_fx,
                    asset_cost_native=calc.retained_parent_cost_native,
                    asset_cost_base=calc.retained_parent_cost_base,
                    allot_qty=allot_qty,
                    zero_cost_basis=False,
                    eff_date=eff_date,
                    eff_ts=eff_ts,
                    corr_id=corr_id,
                )
                generated.append(cil_txn_id)
            return generated

        if action == CorporateActionType.BONUS:
            # Note: transaction_entries.entry_account_type is VARCHAR(24) in 0002_accounting_core
            # (whereas "CORPORATE_ACTION_CLEARING" is 25 chars), so BONUS uses ASSET_POSITION
            # reclassification consistent with SPLIT.
            book_cil = (
                ca.cash_in_lieu_policy == "book_cash"
                and calc.fractional_qty_residual > _ZERO_QTY
                and calc.cash_in_lieu_expected is not None
                and calc.cash_in_lieu_expected > _ZERO_FIAT
            )
            allot_qty = calc.calculated_new_qty or _ZERO_QTY
            bonus_qty = quantize_qty(allot_qty - calc.eligible_quantity)
            if bonus_qty > _ZERO_QTY:
                res = await posting.post_transaction(
                    PostTransactionCommand(
                        user_id=app.user_id,
                        portfolio_id=app.portfolio_id,
                        account_id=app.account_id,
                        txn_type="BONUS",
                        txn_subtype="bonus_shares",
                        trade_date=eff_date,
                        settlement_date=eff_date,
                        settlement_status="CONFIRMED",
                        effective_at=eff_ts,
                        currency=inst_currency,
                        fx_rate_to_base=inst_hist_fx,
                        gross_amount=calc.eligible_cost_basis_native,
                        net_amount=calc.eligible_cost_basis_native,
                        source_type="corporate_action",
                        corporate_action_id=ca.id,
                        corporate_action_application_id=app.id,
                        correlation_id=corr_id,
                        idempotency_key=f"ca:{app.id}:bonus",
                        legs=(
                            JournalLegInput(
                                "ASSET_POSITION", "CREDIT", calc.eligible_cost_basis_native, inst_currency,
                                fx_rate_to_base=inst_hist_fx,
                                instrument_id=ca.instrument_id, quantity=calc.eligible_quantity,
                            ),
                            JournalLegInput(
                                "ASSET_POSITION", "DEBIT", calc.retained_parent_cost_native, inst_currency,
                                fx_rate_to_base=inst_hist_fx,
                                instrument_id=ca.instrument_id, quantity=allot_qty,
                            ),
                        ),
                    )
                )
                generated.append(res.transaction_id)
            if book_cil:
                proceeds = quantize_fiat(calc.cash_in_lieu_expected or _ZERO_FIAT)
                cil_res = await posting.post_transaction(
                    PostTransactionCommand(
                        user_id=app.user_id,
                        portfolio_id=app.portfolio_id,
                        account_id=app.account_id,
                        txn_type="DIVIDEND",
                        txn_subtype="cash_in_lieu",
                        trade_date=eff_date,
                        settlement_date=None,
                        settlement_status="UNCONFIRMED",
                        effective_at=eff_ts,
                        currency=cil_ccy,
                        fx_rate_to_base=cil_fx,
                        gross_amount=proceeds,
                        net_amount=proceeds,
                        source_type="corporate_action",
                        corporate_action_id=ca.id,
                        corporate_action_application_id=app.id,
                        correlation_id=corr_id,
                        idempotency_key=f"ca:{app.id}:cash_in_lieu",
                        legs=(
                            JournalLegInput("CASH", "DEBIT", proceeds, cil_ccy, fx_rate_to_base=cil_fx),
                            JournalLegInput("INCOME_DIVIDEND", "CREDIT", proceeds, cil_ccy, fx_rate_to_base=cil_fx),
                        ),
                    )
                )
                generated.append(cil_res.transaction_id)
            return generated

        if action in (CorporateActionType.DIVIDEND, CorporateActionType.DIVIDEND_REINVEST):
            existing_div = await self._ca_repo.get_dividend_by_ca_account(
                user_id=app.user_id, account_id=app.account_id, corporate_action_id=ca.id
            )
            if existing_div is not None:
                raise ConflictError("DividendRecord already exists for this corporate action and account.")
            div_ccy = ca.currency or inst_currency
            pay_date = ca.pay_date or ca.ex_date
            if approved_fx_rate_to_base is not None:
                fx_rate = approved_fx_rate_to_base
            elif div_ccy == portfolio_base_currency:
                fx_rate = Decimal("1.0000000000")
            else:
                fx_row = await self._ca_repo.get_fx_rate(
                    base_currency=div_ccy,
                    quote_currency=portfolio_base_currency,
                    on_or_before=pay_date,
                )
                if fx_row is None:
                    raise MissingPriceError(
                        f"Missing verified FX rate {div_ccy}/{portfolio_base_currency} on or before {pay_date}."
                    )
                fx_rate = quantize_rate(fx_row.rate)
            net_base = round_half_even_6(CALC_CONTEXT.multiply(calc.net_cash_amount, fx_rate))
            legs = [
                JournalLegInput("CASH", "DEBIT", calc.net_cash_amount, div_ccy, fx_rate_to_base=fx_rate),
                JournalLegInput("INCOME_DIVIDEND", "CREDIT", calc.gross_cash_amount, div_ccy, fx_rate_to_base=fx_rate),
            ]
            fees: list[FeeInput] = []
            if calc.tax_withheld > _ZERO_FIAT:
                legs.insert(1, JournalLegInput("EXPENSE_TAX", "DEBIT", calc.tax_withheld, div_ccy, fx_rate_to_base=fx_rate))
                fees.append(
                    FeeInput(
                        "TDS", True, False, calc.tax_withheld, div_ccy,
                        journal_entry_line_no=2, fx_rate_to_base=fx_rate,
                    )
                )
            div_res = await posting.post_transaction(
                PostTransactionCommand(
                    user_id=app.user_id,
                    portfolio_id=app.portfolio_id,
                    account_id=app.account_id,
                    txn_type="DIVIDEND",
                    txn_subtype="idcw_reinvest" if action == CorporateActionType.DIVIDEND_REINVEST else "cash_dividend",
                    trade_date=pay_date,
                    settlement_date=pay_date,
                    settlement_status="CONFIRMED",
                    effective_at=eff_ts,
                    currency=div_ccy,
                    fx_rate_to_base=fx_rate,
                    gross_amount=calc.gross_cash_amount,
                    net_amount=calc.net_cash_amount,
                    source_type="corporate_action",
                    corporate_action_id=ca.id,
                    corporate_action_application_id=app.id,
                    correlation_id=corr_id,
                    idempotency_key=f"ca:{app.id}:dividend",
                    legs=tuple(legs),
                    fees=tuple(fees),
                )
            )
            generated.append(div_res.transaction_id)

            reinvested_units = calc.reinvested_units
            reinv_nav = quantize_price(req.reinvestment_price) if req.reinvestment_price is not None else None
            if action == CorporateActionType.DIVIDEND_REINVEST and reinvested_units and reinvested_units > _ZERO_QTY:
                if approved_reinv_fx_rate_to_base is not None:
                    reinv_fx = approved_reinv_fx_rate_to_base
                elif inst_currency == div_ccy:
                    reinv_fx = fx_rate
                elif inst_currency == portfolio_base_currency:
                    reinv_fx = Decimal("1.0000000000")
                else:
                    rfx_row = await self._ca_repo.get_fx_rate(
                        base_currency=inst_currency,
                        quote_currency=portfolio_base_currency,
                        on_or_before=pay_date,
                    )
                    if rfx_row is None:
                        raise MissingPriceError(
                            f"Missing verified FX rate {inst_currency}/{portfolio_base_currency} on or before {pay_date}."
                        )
                    reinv_fx = quantize_rate(rfx_row.rate)
                reinv_amt = (
                    calc.reinvestment_amount_inst
                    if calc.reinvestment_amount_inst is not None
                    else calc.net_cash_amount
                )
                if inst_currency == div_ccy:
                    reinv_legs: tuple[JournalLegInput, ...] = (
                        JournalLegInput(
                            "ASSET_POSITION", "DEBIT", reinv_amt, inst_currency,
                            fx_rate_to_base=reinv_fx,
                            instrument_id=ca.instrument_id, quantity=reinvested_units,
                            unit_price=reinv_nav,
                        ),
                        JournalLegInput(
                            "CASH", "CREDIT", reinv_amt, inst_currency,
                            fx_rate_to_base=reinv_fx,
                        ),
                    )
                else:
                    invested_base = round_half_even_6(CALC_CONTEXT.multiply(reinv_amt, reinv_fx))
                    cash_div_amt = (
                        invested_base
                        if div_ccy == portfolio_base_currency
                        else round_half_even_6(CALC_CONTEXT.divide(invested_base, fx_rate))
                    )
                    reinv_legs = (
                        JournalLegInput(
                            "ASSET_POSITION", "DEBIT", reinv_amt, inst_currency,
                            fx_rate_to_base=reinv_fx,
                            instrument_id=ca.instrument_id, quantity=reinvested_units,
                            unit_price=reinv_nav,
                        ),
                        JournalLegInput(
                            "FX_GAIN_LOSS", "CREDIT", reinv_amt, inst_currency,
                            fx_rate_to_base=reinv_fx,
                        ),
                        JournalLegInput(
                            "FX_GAIN_LOSS", "DEBIT", cash_div_amt, div_ccy,
                            fx_rate_to_base=fx_rate,
                        ),
                        JournalLegInput(
                            "CASH", "CREDIT", cash_div_amt, div_ccy,
                            fx_rate_to_base=fx_rate,
                        ),
                    )
                reinv_res = await posting.post_transaction(
                    PostTransactionCommand(
                        user_id=app.user_id,
                        portfolio_id=app.portfolio_id,
                        account_id=app.account_id,
                        txn_type="REINVESTMENT",
                        txn_subtype="idcw_reinvest",
                        trade_date=pay_date,
                        settlement_date=pay_date,
                        settlement_status="CONFIRMED",
                        effective_at=eff_ts,
                        currency=inst_currency,
                        fx_rate_to_base=reinv_fx,
                        gross_amount=reinv_amt,
                        net_amount=reinv_amt,
                        source_type="corporate_action",
                        corporate_action_id=ca.id,
                        corporate_action_application_id=app.id,
                        correlation_id=corr_id,
                        idempotency_key=f"ca:{app.id}:reinvest",
                        legs=reinv_legs,
                    )
                )
                generated.append(reinv_res.transaction_id)

            await self._ca_repo.create_dividend_record(
                DividendRecord(
                    user_id=app.user_id,
                    portfolio_id=app.portfolio_id,
                    account_id=app.account_id,
                    instrument_id=ca.instrument_id,
                    corporate_action_id=ca.id,
                    transaction_id=div_res.transaction_id,
                    dividend_type=(
                        DividendType.IDCW_REINVEST.value
                        if action == CorporateActionType.DIVIDEND_REINVEST
                        else DividendType.CASH_DIVIDEND.value
                    ),
                    ex_date=ca.ex_date,
                    record_date=ca.record_date,
                    pay_date=pay_date,
                    eligible_quantity=calc.eligible_quantity,
                    rate_per_unit=ca.cash_per_unit,
                    gross_amount=calc.gross_cash_amount,
                    tax_withheld=calc.tax_withheld,
                    net_amount=calc.net_cash_amount,
                    currency=div_ccy,
                    fx_rate_to_base=fx_rate,
                    net_amount_base=net_base,
                    base_currency=portfolio_base_currency,
                    reinvested_units=reinvested_units,
                    reinvested_nav=reinv_nav,
                )
            )
            return generated

        if action == CorporateActionType.MERGER:
            tgt = await self._inst_repo.get_by_id(instrument_id=ca.target_instrument_id)  # type: ignore[arg-type]
            if tgt is None:
                raise NotFoundError("Target instrument not found.")
            book_cil = (
                ca.cash_in_lieu_policy == "book_cash"
                and calc.fractional_qty_residual > _ZERO_QTY
                and calc.cash_in_lieu_expected is not None
                and calc.cash_in_lieu_expected > _ZERO_FIAT
            )
            allot_tgt_qty = (
                quantize_qty((calc.calculated_new_qty or _ZERO_QTY) + calc.fractional_qty_residual)
                if book_cil
                else (calc.calculated_new_qty or _ZERO_QTY)
            )
            has_boot = calc.gross_cash_amount > _ZERO_FIAT
            boot_ccy = ca.currency or inst_currency
            boot_fx = (
                approved_fx_rate_to_base
                if approved_fx_rate_to_base is not None
                else (Decimal("1.0000000000") if boot_ccy == portfolio_base_currency else inst_hist_fx)
            )
            tgt_fx = (
                approved_reinv_fx_rate_to_base
                if approved_reinv_fx_rate_to_base is not None
                else (Decimal("1.0000000000") if tgt.currency == portfolio_base_currency else inst_hist_fx)
            )
            target_cost_base = calc.allocated_target_cost_base
            boot_cost_base = quantize_fiat(calc.eligible_cost_basis_base - target_cost_base)
            boot_cash_base = (
                round_half_even_6(CALC_CONTEXT.multiply(calc.gross_cash_amount, boot_fx))
                if has_boot
                else _ZERO_FIAT
            )
            boot_pnl_base = quantize_fiat(boot_cash_base - boot_cost_base) if has_boot else _ZERO_FIAT

            old_cost_native = calc.eligible_cost_basis_native
            target_cost_native = (
                target_cost_base
                if tgt.currency == portfolio_base_currency
                else round_half_even_6(CALC_CONTEXT.divide(target_cost_base, tgt_fx))
            )
            boot_pnl_native = (
                boot_pnl_base
                if boot_ccy == portfolio_base_currency
                else round_half_even_6(CALC_CONTEXT.divide(boot_pnl_base, boot_fx))
            )

            same_ccy = tgt.currency == inst_currency and (not has_boot or boot_ccy == inst_currency)
            if same_ccy and inst_hist_fx == tgt_fx and (not has_boot or inst_hist_fx == boot_fx):
                legs = [
                    JournalLegInput(
                        "ASSET_POSITION", "CREDIT", old_cost_native, inst_currency,
                        fx_rate_to_base=inst_hist_fx,
                        instrument_id=ca.instrument_id, quantity=calc.eligible_quantity,
                    ),
                    JournalLegInput(
                        "ASSET_POSITION", "DEBIT", target_cost_native, tgt.currency,
                        fx_rate_to_base=tgt_fx,
                        instrument_id=tgt.id, quantity=allot_tgt_qty,
                    ),
                ]
                if has_boot:
                    legs.append(
                        JournalLegInput("CASH", "DEBIT", calc.gross_cash_amount, boot_ccy, fx_rate_to_base=boot_fx)
                    )
                    if boot_pnl_native > _ZERO_FIAT:
                        legs.append(
                            JournalLegInput("REALIZED_GAIN_LOSS", "CREDIT", boot_pnl_native, boot_ccy, fx_rate_to_base=boot_fx)
                        )
                    elif boot_pnl_native < _ZERO_FIAT:
                        legs.append(
                            JournalLegInput("REALIZED_GAIN_LOSS", "DEBIT", abs(boot_pnl_native), boot_ccy, fx_rate_to_base=boot_fx)
                        )
            else:
                legs = [
                    JournalLegInput(
                        "ASSET_POSITION", "CREDIT", old_cost_native, inst_currency,
                        fx_rate_to_base=inst_hist_fx,
                        instrument_id=ca.instrument_id, quantity=calc.eligible_quantity,
                    ),
                    JournalLegInput(
                        "FX_GAIN_LOSS", "DEBIT", old_cost_native, inst_currency,
                        fx_rate_to_base=inst_hist_fx,
                    ),
                    JournalLegInput(
                        "ASSET_POSITION", "DEBIT", target_cost_native, tgt.currency,
                        fx_rate_to_base=tgt_fx,
                        instrument_id=tgt.id, quantity=allot_tgt_qty,
                    ),
                    JournalLegInput(
                        "FX_GAIN_LOSS", "CREDIT", target_cost_native, tgt.currency,
                        fx_rate_to_base=tgt_fx,
                    ),
                ]
                if has_boot:
                    legs.append(
                        JournalLegInput("CASH", "DEBIT", calc.gross_cash_amount, boot_ccy, fx_rate_to_base=boot_fx)
                    )
                    if boot_pnl_native > _ZERO_FIAT:
                        legs.append(
                            JournalLegInput("REALIZED_GAIN_LOSS", "CREDIT", boot_pnl_native, boot_ccy, fx_rate_to_base=boot_fx)
                        )
                    elif boot_pnl_native < _ZERO_FIAT:
                        legs.append(
                            JournalLegInput("REALIZED_GAIN_LOSS", "DEBIT", abs(boot_pnl_native), boot_ccy, fx_rate_to_base=boot_fx)
                        )
                    boot_ccy_fx_net = quantize_fiat(calc.gross_cash_amount - boot_pnl_native)
                    if boot_ccy_fx_net > _ZERO_FIAT:
                        legs.append(
                            JournalLegInput("FX_GAIN_LOSS", "CREDIT", boot_ccy_fx_net, boot_ccy, fx_rate_to_base=boot_fx)
                        )
                    elif boot_ccy_fx_net < _ZERO_FIAT:
                        legs.append(
                            JournalLegInput("FX_GAIN_LOSS", "DEBIT", abs(boot_ccy_fx_net), boot_ccy, fx_rate_to_base=boot_fx)
                        )

            total_amt = quantize_fiat(
                target_cost_native
                + (calc.gross_cash_amount if has_boot else _ZERO_FIAT)
                + (abs(boot_pnl_native) if boot_pnl_native < _ZERO_FIAT else _ZERO_FIAT)
            )
            res = await posting.post_transaction(
                PostTransactionCommand(
                    user_id=app.user_id,
                    portfolio_id=app.portfolio_id,
                    account_id=app.account_id,
                    txn_type="MERGER",
                    txn_subtype="merger_in",
                    trade_date=eff_date,
                    settlement_date=None if has_boot else eff_date,
                    settlement_status="UNCONFIRMED" if has_boot else "CONFIRMED",
                    effective_at=eff_ts,
                    currency=inst_currency,
                    fx_rate_to_base=inst_hist_fx,
                    gross_amount=total_amt,
                    net_amount=total_amt,
                    source_type="corporate_action",
                    corporate_action_id=ca.id,
                    corporate_action_application_id=app.id,
                    correlation_id=corr_id,
                    idempotency_key=f"ca:{app.id}:merger",
                    legs=tuple(legs),
                )
            )
            generated.append(res.transaction_id)
            if has_boot:
                await self._ca_repo.create_reconciliation_record(
                    ReconciliationRecord(
                        user_id=app.user_id,
                        portfolio_id=app.portfolio_id,
                        account_id=app.account_id,
                        instrument_id=ca.instrument_id,
                        as_of_date=eff_date,
                        reconciliation_scope="COST_BASIS",
                        source_side="manual_check",
                        ledger_value=target_cost_base,
                        external_value=target_cost_base,
                        difference=_ZERO_FIAT,
                        tolerance_used=_ZERO_FIAT,
                        unit_or_currency=portfolio_base_currency,
                        status="DISCREPANCY_OPEN",
                        resolution_notes=(
                            f"Merger cash boot {calc.gross_cash_amount} {boot_ccy} "
                            f"(allocated boot cost {boot_cost_base}, realized PnL {boot_pnl_base}) "
                            f"from CA {ca.id}; review boot tax/cost-basis treatment."
                        ),
                    )
                )
            if book_cil:
                mrg_cil_ccy = tgt.currency if ca.currency is None else ca.currency
                mrg_cil_fx = (
                    tgt_fx
                    if mrg_cil_ccy == tgt.currency
                    else (
                        approved_fx_rate_to_base
                        if approved_fx_rate_to_base is not None
                        else boot_fx
                    )
                )
                cil_txn_id = await self._post_cash_in_lieu_sell(
                    posting=posting,
                    ca=ca,
                    app=app,
                    calc=calc,
                    asset_instrument_id=tgt.id,
                    asset_currency=tgt.currency,
                    asset_fx=tgt_fx,
                    cil_currency=mrg_cil_ccy,
                    cil_fx=mrg_cil_fx,
                    asset_cost_native=target_cost_native,
                    asset_cost_base=target_cost_base,
                    allot_qty=allot_tgt_qty,
                    zero_cost_basis=False,
                    eff_date=eff_date,
                    eff_ts=eff_ts,
                    corr_id=corr_id,
                )
                generated.append(cil_txn_id)
            return generated

        if action == CorporateActionType.DEMERGER:
            tgt = await self._inst_repo.get_by_id(instrument_id=ca.target_instrument_id)  # type: ignore[arg-type]
            if tgt is None:
                raise NotFoundError("Target instrument not found.")
            book_cil = (
                ca.cash_in_lieu_policy == "book_cash"
                and calc.fractional_qty_residual > _ZERO_QTY
                and calc.cash_in_lieu_expected is not None
                and calc.cash_in_lieu_expected > _ZERO_FIAT
            )
            allot_tgt_qty = (
                quantize_qty((calc.calculated_new_qty or _ZERO_QTY) + calc.fractional_qty_residual)
                if book_cil
                else (calc.calculated_new_qty or _ZERO_QTY)
            )
            tgt_fx = (
                approved_reinv_fx_rate_to_base
                if approved_reinv_fx_rate_to_base is not None
                else (Decimal("1.0000000000") if tgt.currency == portfolio_base_currency else inst_hist_fx)
            )
            dem_cil_ccy = ca.currency or tgt.currency
            dem_cil_fx = (
                approved_fx_rate_to_base
                if approved_fx_rate_to_base is not None
                else (Decimal("1.0000000000") if dem_cil_ccy == portfolio_base_currency else tgt_fx)
            )
            tgt_cost_native = (
                calc.allocated_target_cost_base
                if tgt.currency == portfolio_base_currency
                else round_half_even_6(CALC_CONTEXT.divide(calc.allocated_target_cost_base, tgt_fx))
            )
            if tgt.currency == inst_currency and inst_hist_fx == tgt_fx:
                dem_legs: tuple[JournalLegInput, ...] = (
                    JournalLegInput(
                        "ASSET_POSITION", "CREDIT", calc.eligible_cost_basis_native, inst_currency,
                        fx_rate_to_base=inst_hist_fx,
                        instrument_id=ca.instrument_id, quantity=calc.eligible_quantity,
                    ),
                    JournalLegInput(
                        "ASSET_POSITION", "DEBIT", calc.retained_parent_cost_native, inst_currency,
                        fx_rate_to_base=inst_hist_fx,
                        instrument_id=ca.instrument_id, quantity=calc.eligible_quantity,
                    ),
                    JournalLegInput(
                        "ASSET_POSITION", "DEBIT", tgt_cost_native, tgt.currency,
                        fx_rate_to_base=tgt_fx,
                        instrument_id=tgt.id, quantity=allot_tgt_qty,
                    ),
                )
            else:
                dem_legs = (
                    JournalLegInput(
                        "ASSET_POSITION", "CREDIT", calc.eligible_cost_basis_native, inst_currency,
                        fx_rate_to_base=inst_hist_fx,
                        instrument_id=ca.instrument_id, quantity=calc.eligible_quantity,
                    ),
                    JournalLegInput(
                        "ASSET_POSITION", "DEBIT", calc.retained_parent_cost_native, inst_currency,
                        fx_rate_to_base=inst_hist_fx,
                        instrument_id=ca.instrument_id, quantity=calc.eligible_quantity,
                    ),
                    JournalLegInput(
                        "FX_GAIN_LOSS", "DEBIT", calc.allocated_target_cost_native, inst_currency,
                        fx_rate_to_base=inst_hist_fx,
                    ),
                    JournalLegInput(
                        "ASSET_POSITION", "DEBIT", tgt_cost_native, tgt.currency,
                        fx_rate_to_base=tgt_fx,
                        instrument_id=tgt.id, quantity=allot_tgt_qty,
                    ),
                    JournalLegInput(
                        "FX_GAIN_LOSS", "CREDIT", tgt_cost_native, tgt.currency,
                        fx_rate_to_base=tgt_fx,
                    ),
                )
            res = await posting.post_transaction(
                PostTransactionCommand(
                    user_id=app.user_id,
                    portfolio_id=app.portfolio_id,
                    account_id=app.account_id,
                    txn_type="MERGER",
                    txn_subtype="demerger_spin_off",
                    trade_date=eff_date,
                    settlement_date=eff_date,
                    settlement_status="CONFIRMED",
                    effective_at=eff_ts,
                    currency=inst_currency,
                    fx_rate_to_base=inst_hist_fx,
                    gross_amount=calc.eligible_cost_basis_native,
                    net_amount=calc.eligible_cost_basis_native,
                    source_type="corporate_action",
                    corporate_action_id=ca.id,
                    corporate_action_application_id=app.id,
                    correlation_id=corr_id,
                    idempotency_key=f"ca:{app.id}:demerger",
                    legs=dem_legs,
                )
            )
            generated.append(res.transaction_id)
            if book_cil:
                cil_txn_id = await self._post_cash_in_lieu_sell(
                    posting=posting,
                    ca=ca,
                    app=app,
                    calc=calc,
                    asset_instrument_id=tgt.id,
                    asset_currency=tgt.currency,
                    asset_fx=tgt_fx,
                    cil_currency=dem_cil_ccy,
                    cil_fx=dem_cil_fx,
                    asset_cost_native=tgt_cost_native,
                    asset_cost_base=calc.allocated_target_cost_base,
                    allot_qty=allot_tgt_qty,
                    zero_cost_basis=False,
                    eff_date=eff_date,
                    eff_ts=eff_ts,
                    corr_id=corr_id,
                )
                generated.append(cil_txn_id)
            return generated

        if action == CorporateActionType.RIGHTS_ISSUE:
            sub_qty = calc.reinvested_units or _ZERO_QTY
            if sub_qty > _ZERO_QTY:
                sub_ccy = ca.currency or inst_currency
                sub_fx = (
                    approved_fx_rate_to_base
                    if approved_fx_rate_to_base is not None
                    else (Decimal("1.0000000000") if sub_ccy == portfolio_base_currency else inst_hist_fx)
                )
                tgt_inst_fx = (
                    approved_reinv_fx_rate_to_base
                    if approved_reinv_fx_rate_to_base is not None
                    else (Decimal("1.0000000000") if inst_currency == portfolio_base_currency else sub_fx)
                )
                if sub_ccy == inst_currency and sub_fx == tgt_inst_fx:
                    rights_legs: tuple[JournalLegInput, ...] = (
                        JournalLegInput(
                            "ASSET_POSITION", "DEBIT", calc.net_cash_amount, inst_currency,
                            fx_rate_to_base=tgt_inst_fx,
                            instrument_id=ca.instrument_id, quantity=sub_qty,
                            unit_price=ca.issue_price_per_unit,
                        ),
                        JournalLegInput(
                            "CASH", "CREDIT", calc.net_cash_amount, sub_ccy,
                            fx_rate_to_base=sub_fx,
                        ),
                    )
                    rights_amt = calc.net_cash_amount
                else:
                    sub_base = round_half_even_6(CALC_CONTEXT.multiply(calc.net_cash_amount, sub_fx))
                    inst_amt = (
                        sub_base
                        if inst_currency == portfolio_base_currency
                        else round_half_even_6(CALC_CONTEXT.divide(sub_base, tgt_inst_fx))
                    )
                    inst_unit_price = (
                        quantize_price(CALC_CONTEXT.divide(inst_amt, sub_qty))
                        if sub_qty > _ZERO_QTY
                        else ca.issue_price_per_unit
                    )
                    rights_legs = (
                        JournalLegInput(
                            "ASSET_POSITION", "DEBIT", inst_amt, inst_currency,
                            fx_rate_to_base=tgt_inst_fx,
                            instrument_id=ca.instrument_id, quantity=sub_qty,
                            unit_price=inst_unit_price,
                        ),
                        JournalLegInput(
                            "FX_GAIN_LOSS", "CREDIT", inst_amt, inst_currency,
                            fx_rate_to_base=tgt_inst_fx,
                        ),
                        JournalLegInput(
                            "FX_GAIN_LOSS", "DEBIT", calc.net_cash_amount, sub_ccy,
                            fx_rate_to_base=sub_fx,
                        ),
                        JournalLegInput(
                            "CASH", "CREDIT", calc.net_cash_amount, sub_ccy,
                            fx_rate_to_base=sub_fx,
                        ),
                    )
                    rights_amt = inst_amt
                res = await posting.post_transaction(
                    PostTransactionCommand(
                        user_id=app.user_id,
                        portfolio_id=app.portfolio_id,
                        account_id=app.account_id,
                        txn_type="BUY",
                        txn_subtype="rights_subscribe",
                        trade_date=eff_date,
                        settlement_date=eff_date,
                        settlement_status="CONFIRMED",
                        effective_at=eff_ts,
                        currency=inst_currency,
                        fx_rate_to_base=tgt_inst_fx,
                        gross_amount=rights_amt,
                        net_amount=rights_amt,
                        source_type="corporate_action",
                        corporate_action_id=ca.id,
                        corporate_action_application_id=app.id,
                        correlation_id=corr_id,
                        idempotency_key=f"ca:{app.id}:rights",
                        legs=rights_legs,
                    )
                )
                generated.append(res.transaction_id)
            return generated

        if action in (CorporateActionType.SYMBOL_CHANGE, CorporateActionType.ISIN_CHANGE):
            if req.new_identifier_value:
                id_type = req.new_identifier_type or (
                    "isin" if action == CorporateActionType.ISIN_CHANGE else "nse_symbol"
                )
                await self._ca_repo.rotate_instrument_identifier(
                    instrument_id=ca.instrument_id,
                    id_type=id_type,
                    new_value=req.new_identifier_value.strip(),
                    effective_date=ca.ex_date,
                )
            return generated

        raise InvalidFinancialValueError(f"Unsupported action_type {ca.action_type}.")

    async def _post_cash_in_lieu_sell(
        self,
        *,
        posting: PostingService,
        ca: CorporateAction,
        app: CorporateActionApplication,
        calc: CorporateActionCalcResult,
        asset_instrument_id: UUID,
        asset_currency: str,
        asset_fx: Decimal,
        cil_currency: str,
        cil_fx: Decimal,
        asset_cost_native: Decimal,
        asset_cost_base: Decimal,
        allot_qty: Decimal,
        zero_cost_basis: bool,
        eff_date: date,
        eff_ts: datetime,
        corr_id: UUID,
    ) -> UUID:
        if zero_cost_basis:
            frac_cost_native = _ZERO_FIAT
            frac_cost_base = _ZERO_FIAT
        else:
            frac_cost_native = round_half_even_6(
                CALC_CONTEXT.divide(
                    CALC_CONTEXT.multiply(asset_cost_native, calc.fractional_qty_residual),
                    allot_qty,
                )
            )
            frac_cost_base = round_half_even_6(
                CALC_CONTEXT.divide(
                    CALC_CONTEXT.multiply(asset_cost_base, calc.fractional_qty_residual),
                    allot_qty,
                )
            )
        proceeds = quantize_fiat(calc.cash_in_lieu_expected or _ZERO_FIAT)
        proceeds_base = round_half_even_6(CALC_CONTEXT.multiply(proceeds, cil_fx))
        pnl_base = quantize_fiat(proceeds_base - frac_cost_base)
        pnl_cil = (
            pnl_base
            if cil_currency == asset_currency and cil_fx == asset_fx
            else round_half_even_6(CALC_CONTEXT.divide(pnl_base, cil_fx))
        )

        if cil_currency == asset_currency and cil_fx == asset_fx:
            cil_legs: list[JournalLegInput] = [
                JournalLegInput("CASH", "DEBIT", proceeds, cil_currency, fx_rate_to_base=cil_fx),
                JournalLegInput(
                    "ASSET_POSITION", "CREDIT", frac_cost_native, asset_currency,
                    fx_rate_to_base=asset_fx,
                    instrument_id=asset_instrument_id, quantity=calc.fractional_qty_residual,
                ),
            ]
            if pnl_cil > _ZERO_FIAT:
                cil_legs.append(JournalLegInput("REALIZED_GAIN_LOSS", "CREDIT", pnl_cil, cil_currency, fx_rate_to_base=cil_fx))
            elif pnl_cil < _ZERO_FIAT:
                cil_legs.append(JournalLegInput("REALIZED_GAIN_LOSS", "DEBIT", abs(pnl_cil), cil_currency, fx_rate_to_base=cil_fx))
        else:
            frac_cost_cil = round_half_even_6(CALC_CONTEXT.divide(frac_cost_base, cil_fx))
            cil_legs = [
                JournalLegInput("CASH", "DEBIT", proceeds, cil_currency, fx_rate_to_base=cil_fx),
                JournalLegInput(
                    "ASSET_POSITION", "CREDIT", frac_cost_native, asset_currency,
                    fx_rate_to_base=asset_fx,
                    instrument_id=asset_instrument_id, quantity=calc.fractional_qty_residual,
                ),
            ]
            if pnl_cil > _ZERO_FIAT:
                cil_legs.append(JournalLegInput("REALIZED_GAIN_LOSS", "CREDIT", pnl_cil, cil_currency, fx_rate_to_base=cil_fx))
            elif pnl_cil < _ZERO_FIAT:
                cil_legs.append(JournalLegInput("REALIZED_GAIN_LOSS", "DEBIT", abs(pnl_cil), cil_currency, fx_rate_to_base=cil_fx))
            if frac_cost_native > _ZERO_FIAT:
                cil_legs.append(JournalLegInput("FX_GAIN_LOSS", "DEBIT", frac_cost_native, asset_currency, fx_rate_to_base=asset_fx))
                cil_legs.append(JournalLegInput("FX_GAIN_LOSS", "CREDIT", frac_cost_cil, cil_currency, fx_rate_to_base=cil_fx))

        cil_res = await posting.post_transaction(
            PostTransactionCommand(
                user_id=app.user_id,
                portfolio_id=app.portfolio_id,
                account_id=app.account_id,
                txn_type="SELL",
                txn_subtype="cash_in_lieu",
                trade_date=eff_date,
                settlement_date=None,
                settlement_status="UNCONFIRMED",
                effective_at=eff_ts,
                currency=cil_currency,
                fx_rate_to_base=cil_fx,
                gross_amount=proceeds,
                net_amount=proceeds,
                source_type="corporate_action",
                corporate_action_id=ca.id,
                corporate_action_application_id=app.id,
                correlation_id=corr_id,
                idempotency_key=f"ca:{app.id}:cash_in_lieu",
                legs=tuple(cil_legs),
            )
        )
        return cil_res.transaction_id

    async def _refresh_existing_valuation(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        valuation_date: date,
    ) -> None:
        val_stmt = select(PortfolioValuation).where(
            PortfolioValuation.user_id == user_id,
            PortfolioValuation.portfolio_id == portfolio_id,
            PortfolioValuation.valuation_date == valuation_date,
        )
        val = (await self._db.execute(val_stmt)).scalar_one_or_none()
        if val is None:
            return
        pos_stmt = (
            select(PositionSnapshot)
            .where(
                PositionSnapshot.user_id == user_id,
                PositionSnapshot.portfolio_id == portfolio_id,
                PositionSnapshot.as_of_date <= valuation_date,
            )
            .order_by(
                PositionSnapshot.account_id.asc(),
                PositionSnapshot.instrument_id.asc(),
                PositionSnapshot.as_of_date.desc(),
            )
        )
        seen_keys: set[tuple[UUID, UUID]] = set()
        total_cost = _ZERO_FIAT
        realized_cum = _ZERO_FIAT
        for snap in (await self._db.execute(pos_stmt)).scalars().all():
            k = (snap.account_id, snap.instrument_id)
            if k in seen_keys:
                continue
            seen_keys.add(k)
            realized_cum = quantize_fiat(realized_cum + snap.realized_pnl_cum_base)
            if snap.quantity > _ZERO_QTY:
                total_cost = quantize_fiat(total_cost + snap.cost_basis_base)
        cash_hist_stmt = (
            select(
                TransactionEntry.currency,
                func.coalesce(
                    func.sum(
                        case(
                            (TransactionEntry.direction == "DEBIT", TransactionEntry.amount),
                            else_=-TransactionEntry.amount,
                        )
                    ),
                    _ZERO_FIAT,
                ).label("net_cash"),
            )
            .join(Transaction, TransactionEntry.transaction_id == Transaction.id)
            .where(
                Transaction.user_id == user_id,
                Transaction.portfolio_id == portfolio_id,
                Transaction.trade_date <= valuation_date,
                Transaction.status == "posted",
                TransactionEntry.entry_account_type == "CASH",
            )
            .group_by(TransactionEntry.currency)
        )
        cash_rows = (await self._db.execute(cash_hist_stmt)).all()
        converted_cash = _ZERO_FIAT
        missing_cash_fx = False
        for ccy, row_total_raw in cash_rows:
            row_total = quantize_fiat(row_total_raw)
            if row_total == _ZERO_FIAT:
                continue
            if ccy == val.base_currency:
                converted_cash = quantize_fiat(converted_cash + row_total)
            else:
                fx_row = await self._ca_repo.get_fx_rate(
                    base_currency=ccy,
                    quote_currency=val.base_currency,
                    on_or_before=valuation_date,
                )
                if fx_row is None:
                    missing_cash_fx = True
                    break
                converted_cash = quantize_fiat(
                    converted_cash + round_half_even_6(CALC_CONTEXT.multiply(row_total, fx_row.rate))
                )
        rev_txn = aliased(Transaction)
        txn_stmt = (
            select(Transaction)
            .outerjoin(
                rev_txn,
                and_(
                    rev_txn.reverses_txn_id == Transaction.id,
                    rev_txn.is_reversal.is_(True),
                    rev_txn.status == "posted",
                ),
            )
            .where(
                Transaction.user_id == user_id,
                Transaction.portfolio_id == portfolio_id,
                Transaction.trade_date <= valuation_date,
                Transaction.is_reversal.is_(False),
                Transaction.status == "posted",
                rev_txn.id.is_(None),
            )
        )
        active_txns = list((await self._db.execute(txn_stmt)).scalars().all())
        fees_cum = quantize_fiat(sum((t.total_fees_base for t in active_txns), _ZERO_FIAT))
        taxes_cum = quantize_fiat(sum((t.total_taxes_base for t in active_txns), _ZERO_FIAT))
        rev_div_txn = aliased(Transaction)
        div_stmt = (
            select(TransactionEntry.base_amount)
            .join(Transaction, TransactionEntry.transaction_id == Transaction.id)
            .outerjoin(
                rev_div_txn,
                and_(
                    rev_div_txn.reverses_txn_id == Transaction.id,
                    rev_div_txn.is_reversal.is_(True),
                    rev_div_txn.status == "posted",
                ),
            )
            .where(
                Transaction.user_id == user_id,
                Transaction.portfolio_id == portfolio_id,
                Transaction.trade_date <= valuation_date,
                Transaction.is_reversal.is_(False),
                Transaction.status == "posted",
                rev_div_txn.id.is_(None),
                TransactionEntry.entry_account_type == "INCOME_DIVIDEND",
                TransactionEntry.direction == "CREDIT",
            )
        )
        div_cum = quantize_fiat(sum((await self._db.execute(div_stmt)).scalars().all(), _ZERO_FIAT))

        val.cash_value = _ZERO_FIAT if missing_cash_fx else converted_cash
        val.total_cost_basis = total_cost
        val.valued_market_value = _ZERO_FIAT
        val.total_market_value = None
        val.unrealized_pnl = None
        val.realized_pnl_cum = realized_cum
        val.dividends_cum = div_cum
        val.fees_cum = fees_cum
        val.taxes_cum = taxes_cum
        val.xirr = None
        val.cagr = None
        val.twr_cumulative = None
        val.mwr_cumulative = None
        val.completeness_status = "INCOMPLETE"
        await self._db.flush()

    async def reverse_application(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        application_id: UUID,
        req: ReverseCorporateActionRequest,
    ) -> CorporateActionApplicationOutput:
        app = await self._ca_repo.get_application_by_id(
            user_id=user_id, application_id=application_id, portfolio_id=portfolio_id
        )
        if app is None:
            raise NotFoundError("Corporate action application not found.")

        ca, portfolio = await self._lock_event_and_portfolio(
            user_id=user_id,
            portfolio_id=portfolio_id,
            corporate_action_id=app.corporate_action_id,
        )
        await self._db.refresh(app)
        if app.application_status == CorporateActionAppStatus.REVERSED.value:
            raise ImmutableRecordError("Corporate action application has already been reversed.")
        if app.application_status != CorporateActionAppStatus.APPLIED.value:
            raise ConflictError(
                f"Cannot reverse application in status {app.application_status}; must be APPLIED."
            )

        txns = await self._ca_repo.list_generated_transactions(
            user_id=user_id, portfolio_id=portfolio.id, application_id=app.id
        )
        rev_corr_id = uuid4()
        reversal_svc = ReversalService(self._db)
        reversal_ids: list[UUID] = []
        # Reverse in reverse chronological order so position quantities stay non-negative.
        for orig_txn in reversed(txns):
            rev_res = await reversal_svc.reverse_transaction(
                ReverseTransactionCommand(
                    user_id=user_id,
                    portfolio_id=portfolio.id,
                    transaction_id=orig_txn.id,
                    notes=req.notes,
                    correlation_id=rev_corr_id,
                )
            )
            reversal_ids.append(rev_res.transaction_id)

        app.application_status = CorporateActionAppStatus.REVERSED.value
        app.reversal_correlation_id = rev_corr_id
        app.reversal_txn_id = reversal_ids[0] if reversal_ids else None
        app.reversed_at = datetime.now(timezone.utc)
        await self._ca_repo.save_application(app)
        eff_date = ca.allotment_date or ca.pay_date or ca.ex_date
        await self._refresh_existing_valuation(
            user_id=user_id, portfolio_id=portfolio.id, valuation_date=eff_date
        )
        await append_audit_event(
            self._db,
            event_type="corporate_action.reversed",
            actor_type="user",
            actor_id=user_id,
            resource_type="corporate_action_application",
            resource_id=str(app.id),
            action_metadata={
                "corporate_action_id": str(ca.id),
                "reversed_txn_count": len(reversal_ids),
                "reversal_correlation_id": str(rev_corr_id),
            },
        )
        return _to_app_output(app, generated_txn_ids=[t.id for t in txns])

    async def list_applications(
        self,
        *,
        user_id: UUID,
        portfolio_id: UUID,
        corporate_action_id: UUID | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[CorporateActionApplicationOutput], int]:
        portfolio = await self._portfolio_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")
        rows, total = await self._ca_repo.list_applications(
            user_id=user_id,
            portfolio_id=portfolio.id,
            corporate_action_id=corporate_action_id,
            status=status,
            limit=limit,
            offset=offset,
        )
        return [_to_app_output(r) for r in rows], total

    async def get_application(
        self, *, user_id: UUID, portfolio_id: UUID, application_id: UUID
    ) -> CorporateActionApplicationOutput:
        portfolio = await self._portfolio_repo.get_by_id(
            user_id=user_id, portfolio_id=portfolio_id
        )
        if portfolio is None:
            raise NotFoundError("Portfolio not found.")
        app = await self._ca_repo.get_application_by_id(
            user_id=user_id, application_id=application_id, portfolio_id=portfolio.id
        )
        if app is None:
            raise NotFoundError("Corporate action application not found.")
        txns = await self._ca_repo.list_generated_transactions(
            user_id=user_id, portfolio_id=portfolio.id, application_id=app.id
        )
        return _to_app_output(app, generated_txn_ids=[t.id for t in txns])
