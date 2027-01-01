"""PostgreSQL 18 integration tests for Phase A1.3 Corporate-Action FIFO Handling."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from app.accounting.schemas.corporate_actions import (
    ApplyCorporateActionRequest,
    ApproveCorporateActionRequest,
    CreateCorporateActionRequest,
    PreviewCorporateActionRequest,
    ReverseCorporateActionRequest,
)
from app.accounting.services.commands import (
    JournalLegInput,
    PostTransactionCommand,
    ReverseTransactionCommand,
)
from app.accounting.services.corporate_action_service import (
    CorporateActionApplicationService,
    CorporateActionEventService,
)
from app.accounting.services.posting_service import PostingService
from app.accounting.services.reversal_service import ReversalService
from app.accounting.services.tax_lot_service import Sec112AEvidence, TaxLotReplayService
from app.accounting.types import (
    CorporateActionEventStatus,
    CorporateActionType,
    SettlementStatus,
    SourceType,
    TxnType,
)
from app.core.security import hash_password
from app.db.models.accounting import (
    Account,
    AssetCategory,
    FinancialInstrument,
    Portfolio,
    TaxLot,
    TaxLotDisposal,
)
from app.db.models.user import User
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


async def _seed_a13_context(
    engine: AsyncEngine,
) -> tuple[UUID, UUID, UUID, UUID, UUID]:
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    uid = uuid4()
    async with factory() as s:
        s.add(
            User(
                id=uid,
                email=f"a13-{uid.hex[:8]}@riaan.local",
                password_hash=hash_password("A13StrongPass!9"),
                display_name="A13 Owner",
                role="owner",
            )
        )
        await s.flush()
        p = Portfolio(user_id=uid, name="A13 CA Portfolio", base_currency="INR", is_default=True)
        s.add(p)
        await s.flush()
        a = Account(
            user_id=uid,
            portfolio_id=p.id,
            label="Demat A13",
            account_type="demat_equity",
            institution_name="Zerodha",
            base_currency="INR",
        )
        s.add(a)
        cat = AssetCategory(
            code=f"IN_EQ_A13_{uid.hex[:6]}",
            name="Indian Equity A13",
            asset_group="equity",
            default_allows_fractional=False,
            default_quantity_scale=0,
            default_valuation_basis="market_close",
            default_stale_hours=24,
        )
        s.add(cat)
        await s.flush()
        parent_inst = FinancialInstrument(
            category_id=cat.id,
            canonical_symbol=f"PARENT_{uid.hex[:6]}",
            name="Parent Co",
            exchange_code="NSE",
            currency="INR",
            country_code="IN",
            allows_fractional=False,
            quantity_scale=0,
            valuation_basis="market_close",
        )
        child_inst = FinancialInstrument(
            category_id=cat.id,
            canonical_symbol=f"CHILD_{uid.hex[:6]}",
            name="SpinOff Co",
            exchange_code="NSE",
            currency="INR",
            country_code="IN",
            allows_fractional=False,
            quantity_scale=0,
            valuation_basis="market_close",
        )
        s.add_all([parent_inst, child_inst])
        await s.commit()
    return uid, p.id, a.id, parent_inst.id, child_inst.id


async def test_a13_split_bonus_demerger_rights_and_ca_reversal_fifo_pg(
    db_engine: AsyncEngine,
) -> None:
    uid, pid, aid, parent_id, child_id = await _seed_a13_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as s:
        poster = PostingService(s)
        ca_evt_svc = CorporateActionEventService(s)
        ca_app_svc = CorporateActionApplicationService(s)

        # 1. Deposit cash & BUY 10 shares @ 500 = 5000 on 2022-01-10
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.DEPOSIT,
                trade_date=date(2022, 1, 1),
                settlement_date=date(2022, 1, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2022, 1, 1, 9, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("50000"),
                net_amount=Decimal("50000"),
                is_external_cash_flow=True,
                source_type=SourceType.MANUAL,
                idempotency_key="a13-dep",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("50000"), "INR"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("50000"), "INR"),
                ),
            )
        )
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.BUY,
                trade_date=date(2022, 1, 10),
                settlement_date=date(2022, 1, 10),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2022, 1, 10, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("5000"),
                net_amount=Decimal("5000"),
                source_type=SourceType.MANUAL,
                idempotency_key="a13-buy-1",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("5000"),
                        "INR",
                        instrument_id=parent_id,
                        quantity=Decimal("10"),
                        unit_price=Decimal("500"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("5000"), "INR"),
                ),
            )
        )

        # 2. SPLIT 2:1 on 2023-01-10 -> 20 shares @ 250, holding_period_start_date stays 2022-01-10
        ca_split = await ca_evt_svc.create_event(
            user_id=uid,
            req=CreateCorporateActionRequest(
                instrument_id=parent_id,
                action_type=CorporateActionType.SPLIT,
                ex_date=date(2023, 1, 10),
                ratio_numerator=Decimal("2"),
                ratio_denominator=Decimal("1"),
                source_type="manual",
                external_event_key=f"SPLIT-{uid.hex[:8]}",
                event_status=CorporateActionEventStatus.VERIFIED,
            ),
        )
        prev_split = await ca_app_svc.preview_application(
            user_id=uid,
            portfolio_id=pid,
            corporate_action_id=ca_split.id,
            req=PreviewCorporateActionRequest(account_id=aid),
        )
        await ca_app_svc.approve_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=prev_split.id,
            req=ApproveCorporateActionRequest(preview_sha256=prev_split.preview_sha256 or ""),
        )
        await ca_app_svc.apply_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=prev_split.id,
            req=ApplyCorporateActionRequest(preview_sha256=prev_split.preview_sha256 or ""),
        )

        # 3. BONUS 1:1 on 2024-10-01 -> 20 new bonus shares @ 0 with fresh holding_period_start_date=2024-10-05
        ca_bonus = await ca_evt_svc.create_event(
            user_id=uid,
            req=CreateCorporateActionRequest(
                instrument_id=parent_id,
                action_type=CorporateActionType.BONUS,
                ex_date=date(2024, 10, 1),
                allotment_date=date(2024, 10, 5),
                ratio_numerator=Decimal("1"),
                ratio_denominator=Decimal("1"),
                source_type="manual",
                external_event_key=f"BONUS-{uid.hex[:8]}",
                event_status=CorporateActionEventStatus.VERIFIED,
            ),
        )
        prev_bonus = await ca_app_svc.preview_application(
            user_id=uid,
            portfolio_id=pid,
            corporate_action_id=ca_bonus.id,
            req=PreviewCorporateActionRequest(account_id=aid),
        )
        await ca_app_svc.approve_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=prev_bonus.id,
            req=ApproveCorporateActionRequest(preview_sha256=prev_bonus.preview_sha256 or ""),
        )
        await ca_app_svc.apply_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=prev_bonus.id,
            req=ApplyCorporateActionRequest(preview_sha256=prev_bonus.preview_sha256 or ""),
        )

        # 4. DEMERGER 1:1 into child_inst with cost_allocation_ratio=0.25 on 2025-01-15
        ca_dem = await ca_evt_svc.create_event(
            user_id=uid,
            req=CreateCorporateActionRequest(
                instrument_id=parent_id,
                target_instrument_id=child_id,
                action_type=CorporateActionType.DEMERGER,
                ex_date=date(2025, 1, 15),
                ratio_numerator=Decimal("1"),
                ratio_denominator=Decimal("1"),
                cost_allocation_ratio=Decimal("0.25"),
                source_type="manual",
                external_event_key=f"DEM-{uid.hex[:8]}",
                event_status=CorporateActionEventStatus.VERIFIED,
            ),
        )
        prev_dem = await ca_app_svc.preview_application(
            user_id=uid,
            portfolio_id=pid,
            corporate_action_id=ca_dem.id,
            req=PreviewCorporateActionRequest(account_id=aid),
        )
        await ca_app_svc.approve_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=prev_dem.id,
            req=ApproveCorporateActionRequest(preview_sha256=prev_dem.preview_sha256 or ""),
        )
        await ca_app_svc.apply_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=prev_dem.id,
            req=ApplyCorporateActionRequest(preview_sha256=prev_dem.preview_sha256 or ""),
        )

        # 5. RIGHTS_ISSUE (subscribe 5 shares @ 120) on 2025-02-01
        ca_rights = await ca_evt_svc.create_event(
            user_id=uid,
            req=CreateCorporateActionRequest(
                instrument_id=parent_id,
                action_type=CorporateActionType.RIGHTS_ISSUE,
                ex_date=date(2025, 2, 1),
                ratio_numerator=Decimal("1"),
                ratio_denominator=Decimal("8"),
                issue_price_per_unit=Decimal("120"),
                source_type="manual",
                external_event_key=f"RIGHTS-{uid.hex[:8]}",
                event_status=CorporateActionEventStatus.VERIFIED,
            ),
        )
        prev_rights = await ca_app_svc.preview_application(
            user_id=uid,
            portfolio_id=pid,
            corporate_action_id=ca_rights.id,
            req=PreviewCorporateActionRequest(account_id=aid, subscribed_quantity=Decimal("5")),
        )
        await ca_app_svc.approve_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=prev_rights.id,
            req=ApproveCorporateActionRequest(preview_sha256=prev_rights.preview_sha256 or ""),
        )
        rights_app = await ca_app_svc.apply_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=prev_rights.id,
            req=ApplyCorporateActionRequest(
                preview_sha256=prev_rights.preview_sha256 or "",
                subscribed_quantity=Decimal("5"),
            ),
        )

        # 6. SELL 25 parent shares @ 300 on 2025-03-01 -> 20 from split original (LTCG) + 5 from bonus (STCG, 0 cost)
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.SELL,
                trade_date=date(2025, 3, 1),
                settlement_date=date(2025, 3, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2025, 3, 1, 11, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("7500"),
                net_amount=Decimal("7500"),
                source_type=SourceType.MANUAL,
                idempotency_key="a13-sell-1",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("7500"), "INR"),
                    JournalLegInput(
                        "ASSET_POSITION",
                        "CREDIT",
                        Decimal("7500"),
                        "INR",
                        instrument_id=parent_id,
                        quantity=Decimal("25"),
                        unit_price=Decimal("300"),
                    ),
                ),
            )
        )

        res = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=uid, portfolio_id=pid
        )
        await s.commit()

        disps = list(
            (
                await s.execute(
                    select(TaxLotDisposal)
                    .where(TaxLotDisposal.rebuild_run_id == res.rebuild_run_id)
                    .order_by(TaxLotDisposal.holding_days.desc())
                )
            )
            .scalars()
            .all()
        )
        assert len(disps) == 2
        # Split original 20 shares: acquired 2022-01-10 -> LTCG, unit cost 250 * 0.75 = 187.5 -> 3750
        assert disps[0].term_classification == "LTCG"
        assert disps[0].cost_basis_base == Decimal("3750.000000")
        # Bonus 5 shares: acquired 2024-10-05 -> STCG, cost 0
        assert disps[1].term_classification == "STCG"
        assert disps[1].cost_basis_base == Decimal("0.000000")

        # Verify demerger child lots inherited 2022-01-10 & 2024-10-05 with 25% cost (1250 & 0)
        child_lots = list(
            (
                await s.execute(
                    select(TaxLot)
                    .where(
                        TaxLot.rebuild_run_id == res.rebuild_run_id,
                        TaxLot.instrument_id == child_id,
                    )
                    .order_by(TaxLot.acquired_date.asc())
                )
            )
            .scalars()
            .all()
        )
        assert len(child_lots) == 2
        assert child_lots[0].holding_period_start_date == date(2022, 1, 10)
        assert (child_lots[0].original_qty * child_lots[0].unit_cost_base).quantize(
            Decimal("0.01")
        ) == Decimal("1250.00")
        assert child_lots[1].holding_period_start_date == date(2024, 10, 5)
        assert child_lots[1].unit_cost_base == Decimal("0.0000000000")

        # Verify RIGHTS lot has fresh holding_period_start_date=2025-02-01 & unit_cost_base=120
        rights_lot = (
            await s.execute(
                select(TaxLot).where(
                    TaxLot.rebuild_run_id == res.rebuild_run_id,
                    TaxLot.lot_origin == "RIGHTS",
                )
            )
        ).scalar_one()
        assert rights_lot.holding_period_start_date == date(2025, 2, 1)
        assert rights_lot.unit_cost_base == Decimal("120.0000000000")

        # 7. CA reversal: reverse RIGHTS application and rebuild -> RIGHTS lot disappears
        await ca_app_svc.reverse_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=rights_app.id,
            req=ReverseCorporateActionRequest(notes="Rights cancelled"),
        )
        res_after_rev = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=uid, portfolio_id=pid
        )
        rights_after = (
            await s.execute(
                select(TaxLot).where(
                    TaxLot.rebuild_run_id == res_after_rev.rebuild_run_id,
                    TaxLot.lot_origin == "RIGHTS",
                )
            )
        ).scalars().all()
        assert rights_after == []


async def test_a13_merger_multi_lot_fifo_and_reversal_pg(
    db_engine: AsyncEngine,
) -> None:
    """Verify MERGER preserves per-lot FIFO dates, costs, and tax evidence across multiple parent lots."""
    uid, pid, aid, parent_id, child_id = await _seed_a13_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as s:
        poster = PostingService(s)
        ca_evt_svc = CorporateActionEventService(s)
        ca_app_svc = CorporateActionApplicationService(s)

        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.DEPOSIT,
                trade_date=date(2022, 1, 1),
                settlement_date=date(2022, 1, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2022, 1, 1, 9, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("50000"),
                net_amount=Decimal("50000"),
                is_external_cash_flow=True,
                source_type=SourceType.MANUAL,
                idempotency_key="a13-m-dep",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("50000"), "INR"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("50000"), "INR"),
                ),
            )
        )
        # Lot 1: 10 shares @ 500 = 5000 on 2022-01-10
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.BUY,
                trade_date=date(2022, 1, 10),
                settlement_date=date(2022, 1, 10),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2022, 1, 10, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("5000"),
                net_amount=Decimal("5000"),
                source_type=SourceType.MANUAL,
                idempotency_key="a13-m-buy-1",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("5000"),
                        "INR",
                        instrument_id=parent_id,
                        quantity=Decimal("10"),
                        unit_price=Decimal("500"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("5000"), "INR"),
                ),
            )
        )
        # Lot 2: 10 shares @ 800 = 8000 on 2024-06-15
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.BUY,
                trade_date=date(2024, 6, 15),
                settlement_date=date(2024, 6, 15),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2024, 6, 15, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("8000"),
                net_amount=Decimal("8000"),
                source_type=SourceType.MANUAL,
                idempotency_key="a13-m-buy-2",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("8000"),
                        "INR",
                        instrument_id=parent_id,
                        quantity=Decimal("10"),
                        unit_price=Decimal("800"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("8000"), "INR"),
                ),
            )
        )

        # MERGER 1:2 into child_id on 2025-02-01 -> 5 shares from Lot 1 (@ 1000) + 5 shares from Lot 2 (@ 1600)
        ca_merger = await ca_evt_svc.create_event(
            user_id=uid,
            req=CreateCorporateActionRequest(
                instrument_id=parent_id,
                target_instrument_id=child_id,
                action_type=CorporateActionType.MERGER,
                ex_date=date(2025, 2, 1),
                ratio_numerator=Decimal("1"),
                ratio_denominator=Decimal("2"),
                source_type="manual",
                external_event_key=f"MERGER-{uid.hex[:8]}",
                event_status=CorporateActionEventStatus.VERIFIED,
            ),
        )
        prev_m = await ca_app_svc.preview_application(
            user_id=uid,
            portfolio_id=pid,
            corporate_action_id=ca_merger.id,
            req=PreviewCorporateActionRequest(account_id=aid),
        )
        await ca_app_svc.approve_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=prev_m.id,
            req=ApproveCorporateActionRequest(preview_sha256=prev_m.preview_sha256 or ""),
        )
        merger_app = await ca_app_svc.apply_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=prev_m.id,
            req=ApplyCorporateActionRequest(preview_sha256=prev_m.preview_sha256 or ""),
        )

        res = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=uid, portfolio_id=pid
        )
        target_lots = list(
            (
                await s.execute(
                    select(TaxLot)
                    .where(
                        TaxLot.rebuild_run_id == res.rebuild_run_id,
                        TaxLot.instrument_id == child_id,
                    )
                    .order_by(TaxLot.acquired_date.asc())
                )
            )
            .scalars()
            .all()
        )
        assert len(target_lots) == 2
        assert target_lots[0].lot_origin == "MERGER"
        assert target_lots[0].acquired_date == date(2022, 1, 10)
        assert target_lots[0].holding_period_start_date == date(2022, 1, 10)
        assert target_lots[0].original_qty == Decimal("5.00000000")
        assert target_lots[0].unit_cost_base == Decimal("1000.0000000000")

        assert target_lots[1].lot_origin == "MERGER"
        assert target_lots[1].acquired_date == date(2024, 6, 15)
        assert target_lots[1].holding_period_start_date == date(2024, 6, 15)
        assert target_lots[1].original_qty == Decimal("5.00000000")
        assert target_lots[1].unit_cost_base == Decimal("1600.0000000000")

        # SELL 7 target shares on 2025-04-01 -> 5 LTCG (cost 5000) + 2 STCG (cost 3200)
        sell_res = await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.SELL,
                trade_date=date(2025, 4, 1),
                settlement_date=date(2025, 4, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2025, 4, 1, 11, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("14000"),
                net_amount=Decimal("14000"),
                source_type=SourceType.MANUAL,
                idempotency_key="a13-m-sell",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("14000"), "INR"),
                    JournalLegInput(
                        "ASSET_POSITION",
                        "CREDIT",
                        Decimal("14000"),
                        "INR",
                        instrument_id=child_id,
                        quantity=Decimal("7"),
                        unit_price=Decimal("2000"),
                    ),
                ),
            )
        )
        res_sell = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=uid, portfolio_id=pid
        )
        disps = list(
            (
                await s.execute(
                    select(TaxLotDisposal)
                    .where(TaxLotDisposal.rebuild_run_id == res_sell.rebuild_run_id)
                    .order_by(TaxLotDisposal.holding_days.desc())
                )
            )
            .scalars()
            .all()
        )
        assert len(disps) == 2
        assert disps[0].term_classification == "LTCG"
        assert disps[0].cost_basis_base == Decimal("5000.000000")
        assert disps[1].term_classification == "STCG"
        assert disps[1].cost_basis_base == Decimal("3200.000000")

        # Reverse the SELL first, then reverse MERGER -> rebuild restores the 2 parent BUY lots
        await ReversalService(s).reverse_transaction(
            ReverseTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                transaction_id=sell_res.transaction_id,
                notes="Undo sell before merger reversal",
            )
        )
        await ca_app_svc.reverse_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=merger_app.id,
            req=ReverseCorporateActionRequest(notes="Merger withdrawn"),
        )
        res_m_rev = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=uid, portfolio_id=pid
        )
        restored_parent_lots = list(
            (
                await s.execute(
                    select(TaxLot)
                    .where(
                        TaxLot.rebuild_run_id == res_m_rev.rebuild_run_id,
                        TaxLot.instrument_id == parent_id,
                    )
                    .order_by(TaxLot.acquired_date.asc())
                )
            )
            .scalars()
            .all()
        )
        assert len(restored_parent_lots) == 2
        assert restored_parent_lots[0].remaining_qty == Decimal("10.00000000")
        assert restored_parent_lots[0].unit_cost_base == Decimal("500.0000000000")
        assert restored_parent_lots[1].remaining_qty == Decimal("10.00000000")
        assert restored_parent_lots[1].unit_cost_base == Decimal("800.0000000000")


async def test_a13_reverse_split_cil_dividend_reinvest_and_ca_reversals_pg(
    db_engine: AsyncEngine,
) -> None:
    """Verify REVERSE_SPLIT with cash-in-lieu, DIVIDEND_REINVEST, and SPLIT/BONUS/DEMERGER/REINVEST reversals."""
    uid, pid, aid, parent_id, child_id = await _seed_a13_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as s:
        poster = PostingService(s)
        ca_evt_svc = CorporateActionEventService(s)
        ca_app_svc = CorporateActionApplicationService(s)

        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.DEPOSIT,
                trade_date=date(2023, 1, 1),
                settlement_date=date(2023, 1, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2023, 1, 1, 9, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("50000"),
                net_amount=Decimal("50000"),
                is_external_cash_flow=True,
                source_type=SourceType.MANUAL,
                idempotency_key="a13-r-dep",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("50000"), "INR"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("50000"), "INR"),
                ),
            )
        )
        # BUY 5 shares @ 600 = 3000 on 2023-01-10
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.BUY,
                trade_date=date(2023, 1, 10),
                settlement_date=date(2023, 1, 10),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2023, 1, 10, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("3000"),
                net_amount=Decimal("3000"),
                source_type=SourceType.MANUAL,
                idempotency_key="a13-r-buy",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("3000"),
                        "INR",
                        instrument_id=parent_id,
                        quantity=Decimal("5"),
                        unit_price=Decimal("600"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("3000"), "INR"),
                ),
            )
        )

        # 1. REVERSE_SPLIT 1:2 with cash_in_lieu_policy="book_cash" @ 1200 -> 2 whole shares + 0.5 CIL disposal
        ca_rev_split = await ca_evt_svc.create_event(
            user_id=uid,
            req=CreateCorporateActionRequest(
                instrument_id=parent_id,
                action_type=CorporateActionType.REVERSE_SPLIT,
                ex_date=date(2024, 3, 10),
                ratio_numerator=Decimal("1"),
                ratio_denominator=Decimal("2"),
                cash_per_unit=Decimal("1200"),
                cash_in_lieu_policy="book_cash",
                source_type="manual",
                external_event_key=f"REVSPLIT-{uid.hex[:8]}",
                event_status=CorporateActionEventStatus.VERIFIED,
            ),
        )
        prev_rs = await ca_app_svc.preview_application(
            user_id=uid,
            portfolio_id=pid,
            corporate_action_id=ca_rev_split.id,
            req=PreviewCorporateActionRequest(account_id=aid),
        )
        await ca_app_svc.approve_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=prev_rs.id,
            req=ApproveCorporateActionRequest(preview_sha256=prev_rs.preview_sha256 or ""),
        )
        rs_app = await ca_app_svc.apply_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=prev_rs.id,
            req=ApplyCorporateActionRequest(preview_sha256=prev_rs.preview_sha256 or ""),
        )

        res_rs = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=uid, portfolio_id=pid
        )
        cil_disps = list(
            (
                await s.execute(
                    select(TaxLotDisposal).where(
                        TaxLotDisposal.rebuild_run_id == res_rs.rebuild_run_id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(cil_disps) == 1
        assert cil_disps[0].disposed_qty == Decimal("0.50000000")
        assert cil_disps[0].cost_basis_base == Decimal("600.000000")
        assert cil_disps[0].term_classification == "LTCG"

        rs_lots = list(
            (
                await s.execute(
                    select(TaxLot).where(
                        TaxLot.rebuild_run_id == res_rs.rebuild_run_id,
                        TaxLot.instrument_id == parent_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rs_lots) == 1
        assert rs_lots[0].remaining_qty == Decimal("2.00000000")
        assert rs_lots[0].unit_cost_base == Decimal("1200.0000000000")

        # 2. DIVIDEND_REINVEST -> creates new REINVESTMENT lot, then reverse it
        ca_reinv = await ca_evt_svc.create_event(
            user_id=uid,
            req=CreateCorporateActionRequest(
                instrument_id=parent_id,
                action_type=CorporateActionType.DIVIDEND_REINVEST,
                ex_date=date(2024, 6, 1),
                pay_date=date(2024, 6, 1),
                cash_per_unit=Decimal("1000"),
                currency="INR",
                source_type="manual",
                external_event_key=f"REINV-{uid.hex[:8]}",
                event_status=CorporateActionEventStatus.VERIFIED,
            ),
        )
        prev_reinv = await ca_app_svc.preview_application(
            user_id=uid,
            portfolio_id=pid,
            corporate_action_id=ca_reinv.id,
            req=PreviewCorporateActionRequest(
                account_id=aid, reinvestment_price=Decimal("1000")
            ),
        )
        await ca_app_svc.approve_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=prev_reinv.id,
            req=ApproveCorporateActionRequest(preview_sha256=prev_reinv.preview_sha256 or ""),
        )
        reinv_app = await ca_app_svc.apply_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=prev_reinv.id,
            req=ApplyCorporateActionRequest(preview_sha256=prev_reinv.preview_sha256 or ""),
        )
        res_reinv = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=uid, portfolio_id=pid
        )
        reinv_lots = list(
            (
                await s.execute(
                    select(TaxLot).where(
                        TaxLot.rebuild_run_id == res_reinv.rebuild_run_id,
                        TaxLot.lot_origin == "REINVESTMENT",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(reinv_lots) == 1
        assert reinv_lots[0].original_qty == Decimal("2.00000000")
        assert reinv_lots[0].unit_cost_base == Decimal("1000.0000000000")

        # Reverse DIVIDEND_REINVEST and REVERSE_SPLIT -> back to original 5 shares @ 600
        await ca_app_svc.reverse_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=reinv_app.id,
            req=ReverseCorporateActionRequest(notes="Reinvest reversed"),
        )
        await ca_app_svc.reverse_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=rs_app.id,
            req=ReverseCorporateActionRequest(notes="Reverse split reversed"),
        )
        res_restored = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=uid, portfolio_id=pid
        )
        restored_lots = list(
            (
                await s.execute(
                    select(TaxLot).where(TaxLot.rebuild_run_id == res_restored.rebuild_run_id)
                )
            )
            .scalars()
            .all()
        )
        assert len(restored_lots) == 1
        assert restored_lots[0].remaining_qty == Decimal("5.00000000")
        assert restored_lots[0].unit_cost_base == Decimal("600.0000000000")

        # 3. Verify SPLIT, BONUS, and DEMERGER reversals each cleanly undo their tax-lot effects
        ca_split = await ca_evt_svc.create_event(
            user_id=uid,
            req=CreateCorporateActionRequest(
                instrument_id=parent_id,
                action_type=CorporateActionType.SPLIT,
                ex_date=date(2024, 7, 1),
                ratio_numerator=Decimal("2"),
                ratio_denominator=Decimal("1"),
                source_type="manual",
                external_event_key=f"SP2-{uid.hex[:8]}",
                event_status=CorporateActionEventStatus.VERIFIED,
            ),
        )
        p_sp = await ca_app_svc.preview_application(
            user_id=uid,
            portfolio_id=pid,
            corporate_action_id=ca_split.id,
            req=PreviewCorporateActionRequest(account_id=aid),
        )
        await ca_app_svc.approve_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=p_sp.id,
            req=ApproveCorporateActionRequest(preview_sha256=p_sp.preview_sha256 or ""),
        )
        sp_app = await ca_app_svc.apply_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=p_sp.id,
            req=ApplyCorporateActionRequest(preview_sha256=p_sp.preview_sha256 or ""),
        )
        await ca_app_svc.reverse_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=sp_app.id,
            req=ReverseCorporateActionRequest(notes="Split reversed"),
        )

        ca_bonus = await ca_evt_svc.create_event(
            user_id=uid,
            req=CreateCorporateActionRequest(
                instrument_id=parent_id,
                action_type=CorporateActionType.BONUS,
                ex_date=date(2024, 8, 1),
                ratio_numerator=Decimal("1"),
                ratio_denominator=Decimal("1"),
                source_type="manual",
                external_event_key=f"BN2-{uid.hex[:8]}",
                event_status=CorporateActionEventStatus.VERIFIED,
            ),
        )
        p_bn = await ca_app_svc.preview_application(
            user_id=uid,
            portfolio_id=pid,
            corporate_action_id=ca_bonus.id,
            req=PreviewCorporateActionRequest(account_id=aid),
        )
        await ca_app_svc.approve_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=p_bn.id,
            req=ApproveCorporateActionRequest(preview_sha256=p_bn.preview_sha256 or ""),
        )
        bn_app = await ca_app_svc.apply_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=p_bn.id,
            req=ApplyCorporateActionRequest(preview_sha256=p_bn.preview_sha256 or ""),
        )
        await ca_app_svc.reverse_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=bn_app.id,
            req=ReverseCorporateActionRequest(notes="Bonus reversed"),
        )

        ca_dem = await ca_evt_svc.create_event(
            user_id=uid,
            req=CreateCorporateActionRequest(
                instrument_id=parent_id,
                target_instrument_id=child_id,
                action_type=CorporateActionType.DEMERGER,
                ex_date=date(2024, 9, 1),
                ratio_numerator=Decimal("1"),
                ratio_denominator=Decimal("1"),
                cost_allocation_ratio=Decimal("0.20"),
                source_type="manual",
                external_event_key=f"DM2-{uid.hex[:8]}",
                event_status=CorporateActionEventStatus.VERIFIED,
            ),
        )
        p_dm = await ca_app_svc.preview_application(
            user_id=uid,
            portfolio_id=pid,
            corporate_action_id=ca_dem.id,
            req=PreviewCorporateActionRequest(account_id=aid),
        )
        await ca_app_svc.approve_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=p_dm.id,
            req=ApproveCorporateActionRequest(preview_sha256=p_dm.preview_sha256 or ""),
        )
        dm_app = await ca_app_svc.apply_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=p_dm.id,
            req=ApplyCorporateActionRequest(preview_sha256=p_dm.preview_sha256 or ""),
        )
        await ca_app_svc.reverse_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=dm_app.id,
            req=ReverseCorporateActionRequest(notes="Demerger reversed"),
        )

        res_final = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=uid, portfolio_id=pid
        )
        final_lots = list(
            (
                await s.execute(
                    select(TaxLot).where(TaxLot.rebuild_run_id == res_final.rebuild_run_id)
                )
            )
            .scalars()
            .all()
        )
        assert len(final_lots) == 1
        assert final_lots[0].instrument_id == parent_id
        assert final_lots[0].remaining_qty == Decimal("5.00000000")
        assert final_lots[0].unit_cost_base == Decimal("600.0000000000")


async def test_a13_demerger_sec_112a_fmv_allocation_and_disposal_pg(
    db_engine: AsyncEngine,
) -> None:
    """Verify DEMERGER allocates Sec 112A 2018-01-31 FMV across parent/child and grandfathers child disposal."""
    uid, pid, aid, parent_id, child_id = await _seed_a13_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as s:
        poster = PostingService(s)
        ca_evt_svc = CorporateActionEventService(s)
        ca_app_svc = CorporateActionApplicationService(s)

        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.DEPOSIT,
                trade_date=date(2016, 1, 1),
                settlement_date=date(2016, 1, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2016, 1, 1, 9, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("50000"),
                net_amount=Decimal("50000"),
                is_external_cash_flow=True,
                source_type=SourceType.MANUAL,
                idempotency_key="a13-112a-dep",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("50000"), "INR"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("50000"), "INR"),
                ),
            )
        )
        # Pre-2018 BUY: 10 shares @ 100 = 1000 on 2017-05-10 with 2018-01-31 FMV = 200/share
        buy_res = await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.BUY,
                trade_date=date(2017, 5, 10),
                settlement_date=date(2017, 5, 10),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2017, 5, 10, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("1000"),
                net_amount=Decimal("1000"),
                source_type=SourceType.MANUAL,
                idempotency_key="a13-112a-buy",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("1000"),
                        "INR",
                        instrument_id=parent_id,
                        quantity=Decimal("10"),
                        unit_price=Decimal("100"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("1000"), "INR"),
                ),
            )
        )

        # DEMERGER 1:1 into child_id with cost_allocation_ratio=0.30 on 2024-05-01
        # Parent retains 70% (cost 70, FMV 140), Child gets 30% (cost 30, FMV 60)
        ca_dem = await ca_evt_svc.create_event(
            user_id=uid,
            req=CreateCorporateActionRequest(
                instrument_id=parent_id,
                target_instrument_id=child_id,
                action_type=CorporateActionType.DEMERGER,
                ex_date=date(2024, 5, 1),
                ratio_numerator=Decimal("1"),
                ratio_denominator=Decimal("1"),
                cost_allocation_ratio=Decimal("0.30"),
                source_type="manual",
                external_event_key=f"DEM-112A-{uid.hex[:8]}",
                event_status=CorporateActionEventStatus.VERIFIED,
            ),
        )
        p_dem = await ca_app_svc.preview_application(
            user_id=uid,
            portfolio_id=pid,
            corporate_action_id=ca_dem.id,
            req=PreviewCorporateActionRequest(account_id=aid),
        )
        await ca_app_svc.approve_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=p_dem.id,
            req=ApproveCorporateActionRequest(preview_sha256=p_dem.preview_sha256 or ""),
        )
        await ca_app_svc.apply_application(
            user_id=uid,
            portfolio_id=pid,
            application_id=p_dem.id,
            req=ApplyCorporateActionRequest(preview_sha256=p_dem.preview_sha256 or ""),
        )

        # SELL 10 child shares @ 100 on 2025-03-01 -> Sec 112A grandfathered basis = min(100, max(30, 60)) = 60/share = 600
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=aid,
                txn_type=TxnType.SELL,
                trade_date=date(2025, 3, 1),
                settlement_date=date(2025, 3, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2025, 3, 1, 11, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("1000"),
                net_amount=Decimal("1000"),
                source_type=SourceType.MANUAL,
                idempotency_key="a13-112a-sell-child",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("1000"), "INR"),
                    JournalLegInput(
                        "ASSET_POSITION",
                        "CREDIT",
                        Decimal("1000"),
                        "INR",
                        instrument_id=child_id,
                        quantity=Decimal("10"),
                        unit_price=Decimal("100"),
                    ),
                ),
            )
        )

        res = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=uid,
            portfolio_id=pid,
            sec_112a_evidence_by_txn={
                buy_res.transaction_id: Sec112AEvidence(
                    eligible=True,
                    fmv_2018_01_31_base=Decimal("200"),
                    provenance_note="STT paid on pre-2018 equity buy",
                )
            },
        )
        parent_lot = (
            await s.execute(
                select(TaxLot).where(
                    TaxLot.rebuild_run_id == res.rebuild_run_id,
                    TaxLot.instrument_id == parent_id,
                )
            )
        ).scalar_one()
        child_lot = (
            await s.execute(
                select(TaxLot).where(
                    TaxLot.rebuild_run_id == res.rebuild_run_id,
                    TaxLot.instrument_id == child_id,
                )
            )
        ).scalar_one()
        assert parent_lot.fmv_2018_01_31_base == Decimal("140.0000000000")
        assert child_lot.fmv_2018_01_31_base == Decimal("60.0000000000")
        assert child_lot.sec_112a_eligible is True
        assert child_lot.sec_112a_provenance == "STT paid on pre-2018 equity buy"

        disp = (
            await s.execute(
                select(TaxLotDisposal).where(
                    TaxLotDisposal.rebuild_run_id == res.rebuild_run_id,
                    TaxLotDisposal.tax_lot_id == child_lot.id,
                )
            )
        ).scalar_one()
        assert disp.term_classification == "LTCG"
        assert disp.cost_basis_base == Decimal("600.000000")
        assert disp.realized_gain_base == Decimal("400.000000")


