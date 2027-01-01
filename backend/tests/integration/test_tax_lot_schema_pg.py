"""PostgreSQL 18 integration tests for Phase A1.1 composite ownership FK integrity."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from app.core.security import hash_password
from app.db.models.accounting import (
    Account,
    AssetCategory,
    CorporateAction,
    CorporateActionApplication,
    FinancialInstrument,
    Portfolio,
    TaxLot,
    TaxLotDisposal,
    TaxLotRebuildRun,
)
from app.db.models.user import User
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


async def test_tax_lot_tables_enforce_cross_user_and_cross_portfolio_fks_pg(
    db_engine: AsyncEngine,
) -> None:
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    u1, u2 = uuid4(), uuid4()
    now_utc = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)

    async with factory() as s:
        s.add_all(
            [
                User(
                    id=u1,
                    email=f"tl-u1-{u1.hex[:8]}@riaan.local",
                    password_hash=hash_password("TaxLotU1Pass!9"),
                    display_name="TL U1",
                    role="owner",
                ),
                User(
                    id=u2,
                    email=f"tl-u2-{u2.hex[:8]}@riaan.local",
                    password_hash=hash_password("TaxLotU2Pass!9"),
                    display_name="TL U2",
                    role="owner",
                ),
            ]
        )
        await s.flush()

        p1 = Portfolio(user_id=u1, name="P1", base_currency="INR", is_default=True)
        p1_alt = Portfolio(user_id=u1, name="P1 Alt", base_currency="INR", is_default=False)
        p2 = Portfolio(user_id=u2, name="P2", base_currency="INR", is_default=True)
        s.add_all([p1, p1_alt, p2])
        await s.flush()

        a1 = Account(
            user_id=u1,
            portfolio_id=p1.id,
            label="Demat P1",
            account_type="demat_equity",
            institution_name="Zerodha",
            base_currency="INR",
        )
        a2 = Account(
            user_id=u2,
            portfolio_id=p2.id,
            label="Demat P2",
            account_type="demat_equity",
            institution_name="Zerodha",
            base_currency="INR",
        )
        s.add_all([a1, a2])

        cat = AssetCategory(
            code=f"EQ_TL_{u1.hex[:6]}",
            name="EQ TL",
            asset_group="equity",
            default_allows_fractional=False,
            default_quantity_scale=0,
            default_valuation_basis="market_close",
            default_stale_hours=24,
        )
        s.add(cat)
        await s.flush()

        inst = FinancialInstrument(
            category_id=cat.id,
            canonical_symbol=f"RELIANCE_{u1.hex[:6]}",
            name="Reliance",
            exchange_code="NSE",
            currency="INR",
            allows_fractional=False,
            quantity_scale=0,
            valuation_basis="market_close",
        )
        s.add(inst)
        await s.flush()

        ca = CorporateAction(
            instrument_id=inst.id,
            action_type="BONUS",
            ex_date=date(2026, 6, 1),
            ratio_numerator=Decimal("1"),
            ratio_denominator=Decimal("1"),
            source_type="manual",
            external_event_key=f"BONUS-{u1.hex[:8]}",
            event_status="verified",
        )
        s.add(ca)
        await s.flush()

        ca_app_u2 = CorporateActionApplication(
            corporate_action_id=ca.id,
            user_id=u2,
            portfolio_id=p2.id,
            account_id=a2.id,
            application_seq=1,
            idempotency_key="2" * 64,
            application_status="PREVIEWED",
        )
        ca_app_u1 = CorporateActionApplication(
            corporate_action_id=ca.id,
            user_id=u1,
            portfolio_id=p1.id,
            account_id=a1.id,
            application_seq=1,
            idempotency_key="1" * 64,
            application_status="PREVIEWED",
        )
        run_u1 = TaxLotRebuildRun(
            user_id=u1,
            portfolio_id=p1.id,
            tax_rule_version="in_2025_v1",
            jurisdiction="IN",
            trigger_reason="manual_test",
            status="COMPLETED",
            computed_at=now_utc,
        )
        run_u1_alt = TaxLotRebuildRun(
            user_id=u1,
            portfolio_id=p1_alt.id,
            tax_rule_version="in_2025_v1",
            jurisdiction="IN",
            trigger_reason="manual_test",
            status="COMPLETED",
            computed_at=now_utc,
        )
        run_u2 = TaxLotRebuildRun(
            user_id=u2,
            portfolio_id=p2.id,
            tax_rule_version="in_2025_v1",
            jurisdiction="IN",
            trigger_reason="manual_test",
            status="COMPLETED",
            computed_at=now_utc,
        )
        s.add_all([ca_app_u1, ca_app_u2, run_u1, run_u1_alt, run_u2])
        await s.flush()

        lot_u2 = TaxLot(
            user_id=u2,
            portfolio_id=p2.id,
            account_id=a2.id,
            folio_key="",
            instrument_id=inst.id,
            source_ca_app_id=ca_app_u2.id,
            rebuild_run_id=run_u2.id,
            lot_origin="BONUS",
            acquired_date=date(2026, 6, 1),
            holding_period_start_date=date(2026, 6, 1),
            original_qty=Decimal("10"),
            remaining_qty=Decimal("10"),
            unit_cost_native=Decimal("0"),
            unit_cost_base=Decimal("0"),
            tax_rule_version="in_2025_v1",
            jurisdiction="IN",
            computed_at=now_utc,
        )
        s.add(lot_u2)
        await s.commit()

        # 1. Cross-portfolio rebuild_run_id on TaxLot (same user u1, wrong portfolio p1_alt) -> reject
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(
                    TaxLot(
                        user_id=u1,
                        portfolio_id=p1.id,
                        account_id=a1.id,
                        folio_key="",
                        instrument_id=inst.id,
                        source_ca_app_id=ca_app_u1.id,
                        rebuild_run_id=run_u1_alt.id,
                        lot_origin="BONUS",
                        acquired_date=date(2026, 6, 1),
                        holding_period_start_date=date(2026, 6, 1),
                        original_qty=Decimal("5"),
                        remaining_qty=Decimal("5"),
                        unit_cost_native=Decimal("0"),
                        unit_cost_base=Decimal("0"),
                        tax_rule_version="in_2025_v1",
                        jurisdiction="IN",
                        computed_at=now_utc,
                    )
                )
                await s.flush()

        # 2. Cross-user source_ca_app_id on TaxLot (u1 referencing u2's ca_app) -> reject
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(
                    TaxLot(
                        user_id=u1,
                        portfolio_id=p1.id,
                        account_id=a1.id,
                        folio_key="",
                        instrument_id=inst.id,
                        source_ca_app_id=ca_app_u2.id,
                        rebuild_run_id=run_u1.id,
                        lot_origin="BONUS",
                        acquired_date=date(2026, 6, 1),
                        holding_period_start_date=date(2026, 6, 1),
                        original_qty=Decimal("5"),
                        remaining_qty=Decimal("5"),
                        unit_cost_native=Decimal("0"),
                        unit_cost_base=Decimal("0"),
                        tax_rule_version="in_2025_v1",
                        jurisdiction="IN",
                        computed_at=now_utc,
                    )
                )
                await s.flush()

        # 3. Cross-user tax_lot_id on TaxLotDisposal (u1 referencing u2's tax_lot) -> reject
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(
                    TaxLotDisposal(
                        user_id=u1,
                        portfolio_id=p1.id,
                        tax_lot_id=lot_u2.id,
                        source_ca_app_id=ca_app_u1.id,
                        rebuild_run_id=run_u1.id,
                        disposed_date=date(2026, 7, 1),
                        disposed_qty=Decimal("1"),
                        proceeds_base=Decimal("100"),
                        cost_basis_base=Decimal("0"),
                        realized_gain_base=Decimal("100"),
                        holding_days=30,
                        term_classification="STCG",
                        tax_rule_version="in_2025_v1",
                        jurisdiction="IN",
                        computed_at=now_utc,
                    )
                )
                await s.flush()

        # 4. Cross-portfolio rebuild_run_id on TaxLotDisposal -> reject
        lot_u1 = TaxLot(
            user_id=u1,
            portfolio_id=p1.id,
            account_id=a1.id,
            folio_key="",
            instrument_id=inst.id,
            source_ca_app_id=ca_app_u1.id,
            rebuild_run_id=run_u1.id,
            lot_origin="BONUS",
            acquired_date=date(2026, 6, 1),
            holding_period_start_date=date(2026, 6, 1),
            original_qty=Decimal("5"),
            remaining_qty=Decimal("5"),
            unit_cost_native=Decimal("0"),
            unit_cost_base=Decimal("0"),
            tax_rule_version="in_2025_v1",
            jurisdiction="IN",
            computed_at=now_utc,
        )
        s.add(lot_u1)
        await s.flush()

        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(
                    TaxLotDisposal(
                        user_id=u1,
                        portfolio_id=p1.id,
                        tax_lot_id=lot_u1.id,
                        source_ca_app_id=ca_app_u1.id,
                        rebuild_run_id=run_u1_alt.id,
                        disposed_date=date(2026, 7, 1),
                        disposed_qty=Decimal("1"),
                        proceeds_base=Decimal("100"),
                        cost_basis_base=Decimal("0"),
                        realized_gain_base=Decimal("100"),
                        holding_days=30,
                        term_classification="STCG",
                        tax_rule_version="in_2025_v1",
                        jurisdiction="IN",
                        computed_at=now_utc,
                    )
                )
                await s.flush()
