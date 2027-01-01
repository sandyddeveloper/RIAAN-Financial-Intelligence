"""PostgreSQL 18 integration tests for Phase A1.2 Ordinary FIFO Replay Engine."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from app.accounting.errors import InsufficientPositionError, InvalidFinancialValueError
from app.accounting.services.commands import (
    FeeInput,
    JournalLegInput,
    PostTransactionCommand,
    ReverseTransactionCommand,
)
from app.accounting.services.posting_service import PostingService
from app.accounting.services.reversal_service import ReversalService
from app.accounting.services.tax_lot_service import Sec112AEvidence, TaxLotReplayService
from app.accounting.types import SettlementStatus, SourceType, TxnType
from app.core.security import hash_password
from app.db.models.accounting import (
    Account,
    AssetCategory,
    FinancialInstrument,
    Portfolio,
    PositionSnapshot,
    TaxLot,
    TaxLotDisposal,
    TaxLotRebuildRun,
    Transaction,
    TransactionEntry,
)
from app.db.models.audit import AuditEvent
from app.db.models.user import User
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


async def _seed_a12_context(
    engine: AsyncEngine,
) -> tuple[UUID, UUID, UUID, UUID, UUID]:
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    uid = uuid4()
    async with factory() as s:
        s.add(
            User(
                id=uid,
                email=f"a12-{uid.hex[:8]}@riaan.local",
                password_hash=hash_password("A12StrongPass!9"),
                display_name="A12 Owner",
                role="owner",
            )
        )
        await s.flush()

        p = Portfolio(user_id=uid, name="A12 FIFO Portfolio", base_currency="INR", is_default=True)
        s.add(p)
        await s.flush()

        a1 = Account(
            user_id=uid,
            portfolio_id=p.id,
            label="MF Folio A",
            account_type="mf_folio",
            institution_name="CAMS",
            base_currency="INR",
            metadata_json={"folio": "FOL-A"},
        )
        a2 = Account(
            user_id=uid,
            portfolio_id=p.id,
            label="MF Folio B",
            account_type="mf_folio",
            institution_name="CAMS",
            base_currency="INR",
            metadata_json={"folio": "FOL-B"},
        )
        s.add_all([a1, a2])

        cat = AssetCategory(
            code=f"IN_EQ_A12_{uid.hex[:6]}",
            name="Indian Equity A12",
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
            canonical_symbol=f"TCS_A12_{uid.hex[:6]}",
            name="TCS A12",
            exchange_code="NSE",
            currency="INR",
            country_code="IN",
            allows_fractional=False,
            quantity_scale=0,
            valuation_basis="market_close",
        )
        s.add(inst)
        await s.commit()
    return uid, p.id, a1.id, a2.id, inst.id


def _buy_cmd(
    uid: UUID,
    pid: UUID,
    aid: UUID,
    inst_id: UUID,
    *,
    trade_date: date,
    qty: Decimal,
    unit_price: Decimal,
    idemp: str,
) -> PostTransactionCommand:
    gross = qty * unit_price
    return PostTransactionCommand(
        user_id=uid,
        portfolio_id=pid,
        account_id=aid,
        txn_type=TxnType.BUY,
        trade_date=trade_date,
        settlement_date=trade_date,
        settlement_status=SettlementStatus.CONFIRMED,
        effective_at=datetime(trade_date.year, trade_date.month, trade_date.day, 10, 0, tzinfo=timezone.utc),
        currency="INR",
        gross_amount=gross,
        net_amount=gross,
        source_type=SourceType.MANUAL,
        idempotency_key=idemp,
        legs=(
            JournalLegInput(
                "ASSET_POSITION",
                "DEBIT",
                gross,
                "INR",
                instrument_id=inst_id,
                quantity=qty,
                unit_price=unit_price,
            ),
            JournalLegInput("CASH", "CREDIT", gross, "INR"),
        ),
    )


async def test_a12_fifo_replay_partial_sell_dividends_reversals_112a_and_wac_intact_pg(
    db_engine: AsyncEngine,
) -> None:
    uid, pid, a1_id, a2_id, inst_id = await _seed_a12_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as s:
        poster = PostingService(s)
        # 1. Fund cash on 2017-05-01
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=a1_id,
                txn_type=TxnType.DEPOSIT,
                trade_date=date(2017, 5, 1),
                settlement_date=date(2017, 5, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2017, 5, 1, 9, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("50000"),
                net_amount=Decimal("50000"),
                is_external_cash_flow=True,
                source_type=SourceType.MANUAL,
                idempotency_key="a12-dep-1",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("50000"), "INR"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("50000"), "INR"),
                ),
            )
        )

        # 2. Pre-2018-02-01 BUY: 10 @ 100 (eligible for Sec 112A grandfathering)
        b1 = await poster.post_transaction(
            _buy_cmd(
                uid,
                pid,
                a1_id,
                inst_id,
                trade_date=date(2017, 6, 1),
                qty=Decimal("10"),
                unit_price=Decimal("100"),
                idemp="a12-buy-1",
            )
        )

        # 3. Second BUY on 2024-06-01: 10 @ 200 (STCG when sold on 2025-02-01)
        await poster.post_transaction(
            _buy_cmd(
                uid,
                pid,
                a1_id,
                inst_id,
                trade_date=date(2024, 6, 1),
                qty=Decimal("10"),
                unit_price=Decimal("200"),
                idemp="a12-buy-2",
            )
        )

        # 4. Third BUY that gets reversed (must be excluded from FIFO)
        b_rev = await poster.post_transaction(
            _buy_cmd(
                uid,
                pid,
                a1_id,
                inst_id,
                trade_date=date(2024, 7, 1),
                qty=Decimal("5"),
                unit_price=Decimal("220"),
                idemp="a12-buy-rev",
            )
        )
        await ReversalService(s).reverse_transaction(
            ReverseTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                transaction_id=b_rev.transaction_id,
                notes="Mistaken entry",
                idempotency_key="a12-rev-1",
            )
        )

        # 5. Cash DIVIDEND (MUST NOT open a tax lot)
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=a1_id,
                txn_type=TxnType.DIVIDEND,
                trade_date=date(2024, 8, 1),
                settlement_date=date(2024, 8, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2024, 8, 1, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("500"),
                net_amount=Decimal("500"),
                source_type=SourceType.MANUAL,
                idempotency_key="a12-div-cash",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("500"), "INR"),
                    JournalLegInput("INCOME_DIVIDEND", "CREDIT", Decimal("500"), "INR"),
                ),
            )
        )

        # 6. Unit REINVESTMENT (MUST open a tax lot)
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=a1_id,
                txn_type=TxnType.REINVESTMENT,
                trade_date=date(2024, 9, 1),
                settlement_date=date(2024, 9, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2024, 9, 1, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("500"),
                net_amount=Decimal("500"),
                source_type=SourceType.MANUAL,
                idempotency_key="a12-reinv-1",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("500"),
                        "INR",
                        instrument_id=inst_id,
                        quantity=Decimal("2"),
                        unit_price=Decimal("250"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("500"), "INR"),
                ),
            )
        )

        # 7. SELL 15 units @ 300 on 2025-02-01 -> consumes all 10 of b1 (LTCG + 112A) + 5 of b2 (STCG)
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=a1_id,
                txn_type=TxnType.SELL,
                trade_date=date(2025, 2, 1),
                settlement_date=date(2025, 2, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2025, 2, 1, 11, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("4500"),
                net_amount=Decimal("4500"),
                source_type=SourceType.MANUAL,
                idempotency_key="a12-sell-1",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("4500"), "INR"),
                    JournalLegInput(
                        "ASSET_POSITION",
                        "CREDIT",
                        Decimal("4500"),
                        "INR",
                        instrument_id=inst_id,
                        quantity=Decimal("15"),
                        unit_price=Decimal("300"),
                    ),
                ),
            )
        )

        # Snapshot WAC position before FIFO replay to verify WAC remains untouched
        wac_before = (
            await s.execute(
                select(PositionSnapshot)
                .where(PositionSnapshot.account_id == a1_id, PositionSnapshot.instrument_id == inst_id)
                .order_by(PositionSnapshot.as_of_date.desc())
                .limit(1)
            )
        ).scalar_one()

        res = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=uid,
            portfolio_id=pid,
            sec_112a_evidence_by_txn={
                b1.transaction_id: Sec112AEvidence(
                    eligible=True,
                    fmv_2018_01_31_base=Decimal("180"),
                    provenance_note="NSE 2018-01-31 close 180.00; STT paid on buy & sell",
                )
            },
        )
        await s.commit()

        assert res.lot_count == 3  # b1, b2, reinv (reversed b_rev & cash dividend excluded)
        assert res.disposal_count == 2
        assert res.open_lot_count == 2
        assert len(res.sec_112a_provenance) == 1

        disposals = list(
            (
                await s.execute(
                    select(TaxLotDisposal)
                    .where(TaxLotDisposal.portfolio_id == pid)
                    .order_by(TaxLotDisposal.holding_days.desc())
                )
            )
            .scalars()
            .all()
        )
        assert len(disposals) == 2
        # Lot 1 (b1): 10 units @ 180 grandfathered cost = 1800, proceeds = 3000 -> gain 1200, LTCG
        assert disposals[0].term_classification == "LTCG"
        assert disposals[0].grandfathering_applied is True
        assert disposals[0].cost_basis_base == Decimal("1800.000000")
        assert disposals[0].realized_gain_base == Decimal("1200.000000")
        # Lot 2 (b2): 5 units @ 200 cost = 1000, proceeds = 1500 -> gain 500, STCG
        assert disposals[1].term_classification == "STCG"
        assert disposals[1].grandfathering_applied is False
        assert disposals[1].cost_basis_base == Decimal("1000.000000")
        assert disposals[1].realized_gain_base == Decimal("500.000000")

        # Verify rebuild provenance & audit event
        run_row = await s.get(TaxLotRebuildRun, res.rebuild_run_id)
        assert run_row is not None and run_row.status == "COMPLETED"
        assert run_row.notes is not None
        assert "STT paid on buy & sell" in json.loads(run_row.notes)["sec_112a_provenance"][0]["provenance_note"]
        audit_row = (
            await s.execute(
                select(AuditEvent).where(
                    AuditEvent.event_type == "tax_lots_rebuilt",
                    AuditEvent.resource_id == str(res.rebuild_run_id),
                )
            )
        ).scalar_one()
        assert audit_row is not None

        # Verify WAC snapshot untouched
        wac_after = (
            await s.execute(
                select(PositionSnapshot)
                .where(PositionSnapshot.account_id == a1_id, PositionSnapshot.instrument_id == inst_id)
                .order_by(PositionSnapshot.as_of_date.desc())
                .limit(1)
            )
        ).scalar_one()
        assert wac_after.quantity == wac_before.quantity
        assert wac_after.cost_basis_base == wac_before.cost_basis_base

        # 8. Durable Sec 112A evidence: re-running rebuild with sec_112a_evidence_by_txn=None
        # must reproduce identical 112A grandfathering from tax_lot_evidence!
        res_rebuilt = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=uid, portfolio_id=pid, sec_112a_evidence_by_txn=None
        )
        assert len(res_rebuilt.sec_112a_provenance) == 1
        rebuilt_disposals = (
            await s.execute(
                select(TaxLotDisposal).where(
                    TaxLotDisposal.rebuild_run_id == res_rebuilt.rebuild_run_id,
                    TaxLotDisposal.grandfathering_applied.is_(True),
                )
            )
        ).scalars().all()
        assert len(rebuilt_disposals) == 1
        assert rebuilt_disposals[0].cost_basis_base == Decimal("1800.000000")
        await s.commit()

        # 9. Oversell / folio isolation test: Folio B has 0 units; a disposal in Folio B
        # must fail with InsufficientPositionError even though Folio A has 7 open units!
        oversell_txn = Transaction(
            id=uuid4(),
            user_id=uid,
            portfolio_id=pid,
            account_id=a2_id,
            txn_type="SELL",
            status="posted",
            trade_date=date(2025, 2, 2),
            settlement_date=date(2025, 2, 2),
            settlement_status="CONFIRMED",
            effective_at=datetime(2025, 2, 2, 10, 0, tzinfo=timezone.utc),
            sequence_no=999,
            currency="INR",
            fx_rate_to_base=Decimal("1"),
            base_currency="INR",
            gross_amount=Decimal("300"),
            net_amount=Decimal("300"),
            source_type="manual",
            dedup_hash="f" * 64,
        )
        s.add(oversell_txn)
        await s.flush()
        s.add(
            TransactionEntry(
                transaction_id=oversell_txn.id,
                line_no=1,
                entry_account_type="ASSET_POSITION",
                direction="CREDIT",
                amount=Decimal("300"),
                currency="INR",
                fx_rate_to_base=Decimal("1"),
                base_amount=Decimal("300"),
                base_currency="INR",
                instrument_id=inst_id,
                quantity=Decimal("1"),
                unit_price=Decimal("300"),
            )
        )
        await s.flush()

        with pytest.raises(InsufficientPositionError):
            async with s.begin_nested():
                await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
                    user_id=uid, portfolio_id=pid
                )

        # Previous valid projection remains intact after rolled-back oversell rebuild!
        lots_after_fail = (
            await s.execute(select(TaxLot).where(TaxLot.portfolio_id == pid))
        ).scalars().all()
        assert len(lots_after_fail) == 3


async def test_a12_rev1_transfers_fees_ambiguous_mf_and_multi_entry_sell_pg(
    db_engine: AsyncEngine,
) -> None:
    uid, pid, a1_id, a2_id, inst_id = await _seed_a12_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as s:
        # Seed an ambiguous Indian Mutual Fund (no mf_category) + a second equity for multi-entry sell.
        mf_cat = AssetCategory(
            code=f"MF_A12_{uid.hex[:6]}",
            name="MF A12",
            asset_group="mutual_fund",
            default_allows_fractional=True,
            default_quantity_scale=3,
            default_valuation_basis="nav_eod",
            default_stale_hours=72,
        )
        eq_cat = (
            await s.execute(select(AssetCategory).limit(1))
        ).scalar_one()
        s.add(mf_cat)
        await s.flush()

        mf_inst = FinancialInstrument(
            category_id=mf_cat.id,
            canonical_symbol=f"AMBIG_MF_{uid.hex[:6]}",
            name="Ambiguous Indian MF",
            exchange_code="AMFI",
            currency="INR",
            country_code="IN",
            allows_fractional=True,
            quantity_scale=3,
            valuation_basis="nav_eod",
            metadata_json={},
        )
        inst2 = FinancialInstrument(
            category_id=eq_cat.id,
            canonical_symbol=f"INFY_A12_{uid.hex[:6]}",
            name="Infosys A12",
            exchange_code="NSE",
            currency="INR",
            country_code="IN",
            allows_fractional=False,
            quantity_scale=0,
            valuation_basis="market_close",
        )
        s.add_all([mf_inst, inst2])
        await s.commit()

        poster = PostingService(s)
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=a1_id,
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
                idempotency_key="r1-dep",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("50000"), "INR"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("50000"), "INR"),
                ),
            )
        )

        # 1. BUY 10 @ 500 + 20 capitalized brokerage -> unit_cost_base must be 502.00
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=a1_id,
                txn_type=TxnType.BUY,
                trade_date=date(2023, 2, 1),
                settlement_date=date(2023, 2, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2023, 2, 1, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("5000"),
                net_amount=Decimal("5020"),
                source_type=SourceType.MANUAL,
                idempotency_key="r1-buy-fee",
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("5020"),
                        "INR",
                        instrument_id=inst_id,
                        quantity=Decimal("10"),
                        unit_price=Decimal("500"),
                        capitalized_fee_amount=Decimal("20"),
                        capitalized_fee_base_amount=Decimal("20"),
                    ),
                    JournalLegInput("CASH", "CREDIT", Decimal("5020"), "INR"),
                ),
                fees=(
                    FeeInput(
                        "BROKERAGE",
                        False,
                        True,
                        Decimal("20"),
                        "INR",
                        journal_entry_line_no=1,
                    ),
                ),
            )
        )

        # 2. Internal TRANSFER_OUT (4 units from Folio A) -> TRANSFER_IN (4 units to Folio B)
        corr = uuid4()
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=a1_id,
                txn_type=TxnType.TRANSFER_OUT,
                trade_date=date(2024, 6, 1),
                settlement_date=date(2024, 6, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2024, 6, 1, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("2008"),
                net_amount=Decimal("2008"),
                source_type=SourceType.MANUAL,
                idempotency_key="r1-tout",
                correlation_id=corr,
                legs=(
                    JournalLegInput(
                        "COST_BASIS_CLEARING",
                        "DEBIT",
                        Decimal("2008"),
                        "INR",
                    ),
                    JournalLegInput(
                        "ASSET_POSITION",
                        "CREDIT",
                        Decimal("2008"),
                        "INR",
                        instrument_id=inst_id,
                        quantity=Decimal("4"),
                        unit_price=Decimal("502"),
                    ),
                ),
            )
        )
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=a2_id,
                txn_type=TxnType.TRANSFER_IN,
                trade_date=date(2024, 6, 1),
                settlement_date=date(2024, 6, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2024, 6, 1, 10, 1, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("2008"),
                net_amount=Decimal("2008"),
                source_type=SourceType.MANUAL,
                idempotency_key="r1-tin",
                correlation_id=corr,
                legs=(
                    JournalLegInput(
                        "ASSET_POSITION",
                        "DEBIT",
                        Decimal("2008"),
                        "INR",
                        instrument_id=inst_id,
                        quantity=Decimal("4"),
                        unit_price=Decimal("502"),
                    ),
                    JournalLegInput(
                        "COST_BASIS_CLEARING",
                        "CREDIT",
                        Decimal("2008"),
                        "INR",
                    ),
                ),
            )
        )

        # 3. Ambiguous MF BUY & SELL -> must classify as UNKNOWN (not equity_mf)
        await poster.post_transaction(
            _buy_cmd(
                uid,
                pid,
                a1_id,
                mf_inst.id,
                trade_date=date(2023, 3, 1),
                qty=Decimal("10"),
                unit_price=Decimal("100"),
                idemp="r1-mf-buy",
            )
        )
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=a1_id,
                txn_type=TxnType.SELL,
                trade_date=date(2025, 4, 1),
                settlement_date=date(2025, 4, 1),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2025, 4, 1, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("1200"),
                net_amount=Decimal("1200"),
                source_type=SourceType.MANUAL,
                idempotency_key="r1-mf-sell",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("1200"), "INR"),
                    JournalLegInput(
                        "ASSET_POSITION",
                        "CREDIT",
                        Decimal("1200"),
                        "INR",
                        instrument_id=mf_inst.id,
                        quantity=Decimal("10"),
                        unit_price=Decimal("120"),
                    ),
                ),
            )
        )

        # 4. Multi-entry SELL (2 ASSET_POSITION credit entries in one SELL txn):
        # Buy 2 of inst2 @ 100, then sell 1 of inst_id (600) + 2 of inst2 (300) = 900 net_amount.
        await poster.post_transaction(
            _buy_cmd(
                uid,
                pid,
                a1_id,
                inst2.id,
                trade_date=date(2024, 1, 1),
                qty=Decimal("2"),
                unit_price=Decimal("100"),
                idemp="r1-buy-inst2",
            )
        )
        multi_sell_id = uuid4()
        s.add(
            Transaction(
                id=multi_sell_id,
                user_id=uid,
                portfolio_id=pid,
                account_id=a1_id,
                txn_type="SELL",
                status="posted",
                trade_date=date(2025, 5, 1),
                settlement_date=date(2025, 5, 1),
                settlement_status="CONFIRMED",
                effective_at=datetime(2025, 5, 1, 10, 0, tzinfo=timezone.utc),
                sequence_no=500,
                currency="INR",
                fx_rate_to_base=Decimal("1"),
                base_currency="INR",
                gross_amount=Decimal("900"),
                net_amount=Decimal("900"),
                source_type="manual",
                dedup_hash="e" * 64,
            )
        )
        await s.flush()
        s.add_all(
            [
                TransactionEntry(
                    transaction_id=multi_sell_id,
                    line_no=1,
                    entry_account_type="CASH",
                    direction="DEBIT",
                    amount=Decimal("900"),
                    currency="INR",
                    fx_rate_to_base=Decimal("1"),
                    base_amount=Decimal("900"),
                    base_currency="INR",
                ),
                TransactionEntry(
                    transaction_id=multi_sell_id,
                    line_no=2,
                    entry_account_type="ASSET_POSITION",
                    direction="CREDIT",
                    amount=Decimal("600"),
                    currency="INR",
                    fx_rate_to_base=Decimal("1"),
                    base_amount=Decimal("600"),
                    base_currency="INR",
                    instrument_id=inst_id,
                    quantity=Decimal("1"),
                    unit_price=Decimal("600"),
                ),
                TransactionEntry(
                    transaction_id=multi_sell_id,
                    line_no=3,
                    entry_account_type="ASSET_POSITION",
                    direction="CREDIT",
                    amount=Decimal("300"),
                    currency="INR",
                    fx_rate_to_base=Decimal("1"),
                    base_amount=Decimal("300"),
                    base_currency="INR",
                    instrument_id=inst2.id,
                    quantity=Decimal("2"),
                    unit_price=Decimal("150"),
                ),
            ]
        )
        await s.flush()

        res = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=uid, portfolio_id=pid
        )
        await s.commit()

        # Verify transferred lot in Folio B preserved acquired_date=2023-02-01 & unit_cost_base=502
        lot_b = (
            await s.execute(
                select(TaxLot).where(
                    TaxLot.rebuild_run_id == res.rebuild_run_id,
                    TaxLot.account_id == a2_id,
                    TaxLot.lot_origin == "TRANSFER_IN",
                )
            )
        ).scalar_one()
        assert lot_b.acquired_date == date(2023, 2, 1)
        assert lot_b.holding_period_start_date == date(2023, 2, 1)
        assert lot_b.unit_cost_base == Decimal("502.0000000000")
        assert lot_b.remaining_qty == Decimal("4.000000000000")

        # Verify ambiguous MF disposal classified as UNKNOWN
        mf_lot = (
            await s.execute(
                select(TaxLot).where(
                    TaxLot.rebuild_run_id == res.rebuild_run_id,
                    TaxLot.instrument_id == mf_inst.id,
                )
            )
        ).scalar_one()
        mf_disp = (
            await s.execute(
                select(TaxLotDisposal).where(TaxLotDisposal.tax_lot_id == mf_lot.id)
            )
        ).scalar_one()
        assert mf_disp.term_classification == "UNKNOWN"

        # Verify multi-entry SELL total proceeds == 900.000000 (not 1800!)
        multi_disps = (
            await s.execute(
                select(TaxLotDisposal).where(
                    TaxLotDisposal.disposal_txn_id == multi_sell_id
                )
            )
        ).scalars().all()
        assert len(multi_disps) == 2
        assert sum(d.proceeds_base for d in multi_disps) == Decimal("900.000000")


async def test_a12_rev2_transfer_buffer_edge_cases_pg(
    db_engine: AsyncEngine,
) -> None:
    uid, pid, a1_id, a2_id, inst_id = await _seed_a12_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as s:
        poster = PostingService(s)
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=a1_id,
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
                idempotency_key="r2-dep",
                legs=(
                    JournalLegInput("CASH", "DEBIT", Decimal("50000"), "INR"),
                    JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("50000"), "INR"),
                ),
            )
        )
        # Lot 1: 4 @ 100 on 2023-01-10; Lot 2: 4 @ 200 on 2023-06-10
        await poster.post_transaction(
            _buy_cmd(
                uid,
                pid,
                a1_id,
                inst_id,
                trade_date=date(2023, 1, 10),
                qty=Decimal("4"),
                unit_price=Decimal("100"),
                idemp="r2-buy-1",
            )
        )
        b2_res = await poster.post_transaction(
            _buy_cmd(
                uid,
                pid,
                a1_id,
                inst_id,
                trade_date=date(2023, 6, 10),
                qty=Decimal("4"),
                unit_price=Decimal("200"),
                idemp="r2-buy-2",
            )
        )

        # Two separate transfer pairs (corr_1: 4 units from Lot 1; corr_2: 3 units from Lot 2)
        corr_1, corr_2 = uuid4(), uuid4()
        for idx, (corr, qty, px, d_out) in enumerate(
            [
                (corr_1, Decimal("4"), Decimal("100"), date(2024, 1, 10)),
                (corr_2, Decimal("3"), Decimal("200"), date(2024, 2, 10)),
            ],
            start=1,
        ):
            amt = qty * px
            await poster.post_transaction(
                PostTransactionCommand(
                    user_id=uid,
                    portfolio_id=pid,
                    account_id=a1_id,
                    txn_type=TxnType.TRANSFER_OUT,
                    trade_date=d_out,
                    settlement_date=d_out,
                    settlement_status=SettlementStatus.CONFIRMED,
                    effective_at=datetime(
                        d_out.year, d_out.month, d_out.day, 10, 0, tzinfo=timezone.utc
                    ),
                    currency="INR",
                    gross_amount=amt,
                    net_amount=amt,
                    source_type=SourceType.MANUAL,
                    idempotency_key=f"r2-tout-{idx}",
                    correlation_id=corr,
                    legs=(
                        JournalLegInput("COST_BASIS_CLEARING", "DEBIT", amt, "INR"),
                        JournalLegInput(
                            "ASSET_POSITION",
                            "CREDIT",
                            amt,
                            "INR",
                            instrument_id=inst_id,
                            quantity=qty,
                            unit_price=px,
                        ),
                    ),
                )
            )

        # Receive corr_2 in two partial TRANSFER_INs (2 + 1 = 3), then corr_1 (4)
        for key, corr, qty, px, d_in in [
            ("r2-tin-2a", corr_2, Decimal("2"), Decimal("200"), date(2024, 2, 11)),
            ("r2-tin-2b", corr_2, Decimal("1"), Decimal("200"), date(2024, 2, 12)),
            ("r2-tin-1", corr_1, Decimal("4"), Decimal("100"), date(2024, 2, 13)),
        ]:
            amt = qty * px
            await poster.post_transaction(
                PostTransactionCommand(
                    user_id=uid,
                    portfolio_id=pid,
                    account_id=a2_id,
                    txn_type=TxnType.TRANSFER_IN,
                    trade_date=d_in,
                    settlement_date=d_in,
                    settlement_status=SettlementStatus.CONFIRMED,
                    effective_at=datetime(
                        d_in.year, d_in.month, d_in.day, 11, 0, tzinfo=timezone.utc
                    ),
                    currency="INR",
                    gross_amount=amt,
                    net_amount=amt,
                    source_type=SourceType.MANUAL,
                    idempotency_key=key,
                    correlation_id=corr,
                    legs=(
                        JournalLegInput(
                            "ASSET_POSITION",
                            "DEBIT",
                            amt,
                            "INR",
                            instrument_id=inst_id,
                            quantity=qty,
                            unit_price=px,
                        ),
                        JournalLegInput("COST_BASIS_CLEARING", "CREDIT", amt, "INR"),
                    ),
                )
            )

        res = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=uid, portfolio_id=pid
        )
        dest_lots = list(
            (
                await s.execute(
                    select(TaxLot)
                    .where(
                        TaxLot.rebuild_run_id == res.rebuild_run_id,
                        TaxLot.account_id == a2_id,
                    )
                    .order_by(TaxLot.acquired_date.asc(), TaxLot.original_qty.desc())
                )
            )
            .scalars()
            .all()
        )
        assert len(dest_lots) == 3
        assert sum(lot.original_qty for lot in dest_lots) == Decimal("7.000000000000")
        # corr_1 lot preserved 2023-01-10 @ 100; corr_2 partial lots preserved 2023-06-10 @ 200
        assert dest_lots[0].acquired_date == date(2023, 1, 10)
        assert dest_lots[0].unit_cost_base == Decimal("100.0000000000")
        assert dest_lots[1].acquired_date == date(2023, 6, 10)
        assert dest_lots[1].unit_cost_base == Decimal("200.0000000000")
        assert dest_lots[2].acquired_date == date(2023, 6, 10)
        assert dest_lots[2].original_qty == Decimal("1.000000000000")

        # Mismatched correlation_id on TRANSFER_IN -> rejected & rolled back
        with pytest.raises(InvalidFinancialValueError):
            async with s.begin_nested():
                await poster.post_transaction(
                    PostTransactionCommand(
                        user_id=uid,
                        portfolio_id=pid,
                        account_id=a2_id,
                        txn_type=TxnType.TRANSFER_IN,
                        trade_date=date(2024, 3, 1),
                        settlement_date=date(2024, 3, 1),
                        settlement_status=SettlementStatus.CONFIRMED,
                        effective_at=datetime(2024, 3, 1, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("200"),
                        net_amount=Decimal("200"),
                        source_type=SourceType.MANUAL,
                        idempotency_key="r2-tin-mismatch",
                        correlation_id=uuid4(),
                        legs=(
                            JournalLegInput(
                                "ASSET_POSITION",
                                "DEBIT",
                                Decimal("200"),
                                "INR",
                                instrument_id=inst_id,
                                quantity=Decimal("1"),
                                unit_price=Decimal("200"),
                            ),
                            JournalLegInput("COST_BASIS_CLEARING", "CREDIT", Decimal("200"), "INR"),
                        ),
                    )
                )
                await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
                    user_id=uid, portfolio_id=pid
                )

        # Uncorrelated transfer pair (correlation_id=None on both OUT and IN) -> rejected & rolled back
        with pytest.raises(InvalidFinancialValueError):
            async with s.begin_nested():
                await poster.post_transaction(
                    PostTransactionCommand(
                        user_id=uid,
                        portfolio_id=pid,
                        account_id=a1_id,
                        txn_type=TxnType.TRANSFER_OUT,
                        trade_date=date(2024, 4, 1),
                        settlement_date=date(2024, 4, 1),
                        settlement_status=SettlementStatus.CONFIRMED,
                        effective_at=datetime(2024, 4, 1, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("200"),
                        net_amount=Decimal("200"),
                        source_type=SourceType.MANUAL,
                        idempotency_key="r2-tout-none",
                        correlation_id=None,
                        legs=(
                            JournalLegInput("COST_BASIS_CLEARING", "DEBIT", Decimal("200"), "INR"),
                            JournalLegInput(
                                "ASSET_POSITION",
                                "CREDIT",
                                Decimal("200"),
                                "INR",
                                instrument_id=inst_id,
                                quantity=Decimal("1"),
                                unit_price=Decimal("200"),
                            ),
                        ),
                    )
                )
                await poster.post_transaction(
                    PostTransactionCommand(
                        user_id=uid,
                        portfolio_id=pid,
                        account_id=a2_id,
                        txn_type=TxnType.TRANSFER_IN,
                        trade_date=date(2024, 4, 1),
                        settlement_date=date(2024, 4, 1),
                        settlement_status=SettlementStatus.CONFIRMED,
                        effective_at=datetime(2024, 4, 1, 11, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("200"),
                        net_amount=Decimal("200"),
                        source_type=SourceType.MANUAL,
                        idempotency_key="r2-tin-none",
                        correlation_id=None,
                        legs=(
                            JournalLegInput(
                                "ASSET_POSITION",
                                "DEBIT",
                                Decimal("200"),
                                "INR",
                                instrument_id=inst_id,
                                quantity=Decimal("1"),
                                unit_price=Decimal("200"),
                            ),
                            JournalLegInput("COST_BASIS_CLEARING", "CREDIT", Decimal("200"), "INR"),
                        ),
                    )
                )
                await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
                    user_id=uid, portfolio_id=pid
                )

        # Standalone uncorrelated TRANSFER_OUT (correlation_id=None, no TRANSFER_IN) -> rejected & rolled back
        with pytest.raises(InvalidFinancialValueError):
            async with s.begin_nested():
                await poster.post_transaction(
                    PostTransactionCommand(
                        user_id=uid,
                        portfolio_id=pid,
                        account_id=a1_id,
                        txn_type=TxnType.TRANSFER_OUT,
                        trade_date=date(2024, 4, 2),
                        settlement_date=date(2024, 4, 2),
                        settlement_status=SettlementStatus.CONFIRMED,
                        effective_at=datetime(2024, 4, 2, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("200"),
                        net_amount=Decimal("200"),
                        source_type=SourceType.MANUAL,
                        idempotency_key="r2-tout-standalone-none",
                        correlation_id=None,
                        legs=(
                            JournalLegInput("COST_BASIS_CLEARING", "DEBIT", Decimal("200"), "INR"),
                            JournalLegInput(
                                "ASSET_POSITION",
                                "CREDIT",
                                Decimal("200"),
                                "INR",
                                instrument_id=inst_id,
                                quantity=Decimal("1"),
                                unit_price=Decimal("200"),
                            ),
                        ),
                    )
                )
                await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
                    user_id=uid, portfolio_id=pid
                )

        # Verify previous valid projection remains intact after rolled-back rebuilds
        lots_after = (
            await s.execute(select(TaxLot).where(TaxLot.rebuild_run_id == res.rebuild_run_id))
        ).scalars().all()
        assert len(lots_after) == 5

        # Correlated but unmatched TRANSFER_OUT (correlation_id set, no TRANSFER_IN) -> rejected & rolled back
        with pytest.raises(InvalidFinancialValueError):
            async with s.begin_nested():
                await poster.post_transaction(
                    PostTransactionCommand(
                        user_id=uid,
                        portfolio_id=pid,
                        account_id=a1_id,
                        txn_type=TxnType.TRANSFER_OUT,
                        trade_date=date(2024, 4, 3),
                        settlement_date=date(2024, 4, 3),
                        settlement_status=SettlementStatus.CONFIRMED,
                        effective_at=datetime(2024, 4, 3, 10, 0, tzinfo=timezone.utc),
                        currency="INR",
                        gross_amount=Decimal("200"),
                        net_amount=Decimal("200"),
                        source_type=SourceType.MANUAL,
                        idempotency_key="r2-tout-unmatched-corr",
                        correlation_id=uuid4(),
                        legs=(
                            JournalLegInput("COST_BASIS_CLEARING", "DEBIT", Decimal("200"), "INR"),
                            JournalLegInput(
                                "ASSET_POSITION",
                                "CREDIT",
                                Decimal("200"),
                                "INR",
                                instrument_id=inst_id,
                                quantity=Decimal("1"),
                                unit_price=Decimal("200"),
                            ),
                        ),
                    )
                )
                await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
                    user_id=uid, portfolio_id=pid
                )

        # Explicit EXTERNAL_TRANSFER_OUT -> succeeds, creates 0 disposals, preserves tax-lot history
        await poster.post_transaction(
            PostTransactionCommand(
                user_id=uid,
                portfolio_id=pid,
                account_id=a1_id,
                txn_type=TxnType.TRANSFER_OUT,
                txn_subtype="EXTERNAL_TRANSFER_OUT",
                trade_date=date(2024, 4, 4),
                settlement_date=date(2024, 4, 4),
                settlement_status=SettlementStatus.CONFIRMED,
                effective_at=datetime(2024, 4, 4, 10, 0, tzinfo=timezone.utc),
                currency="INR",
                gross_amount=Decimal("200"),
                net_amount=Decimal("200"),
                source_type=SourceType.MANUAL,
                idempotency_key="r2-tout-external",
                legs=(
                    JournalLegInput("COST_BASIS_CLEARING", "DEBIT", Decimal("200"), "INR"),
                    JournalLegInput(
                        "ASSET_POSITION",
                        "CREDIT",
                        Decimal("200"),
                        "INR",
                        instrument_id=inst_id,
                        quantity=Decimal("1"),
                        unit_price=Decimal("200"),
                    ),
                ),
            )
        )
        res_ext = await TaxLotReplayService(s).rebuild_portfolio_tax_lots(
            user_id=uid,
            portfolio_id=pid,
            sec_112a_evidence_by_txn={
                b2_res.transaction_id: Sec112AEvidence(
                    eligible=True,
                    fmv_2018_01_31_base=Decimal("195.50"),
                    provenance_note="Verified transfer-out evidence record",
                )
            },
        )
        assert res_ext.disposal_count == 0
        run_ext = await s.get(TaxLotRebuildRun, res_ext.rebuild_run_id)
        assert run_ext is not None and run_ext.notes is not None
        ext_hist = json.loads(run_ext.notes)["external_transfers_out"]
        assert len(ext_hist) == 1
        assert ext_hist[0]["qty"] == "1.000000000000"
        assert ext_hist[0]["acquired_date"] == "2023-06-10"
        assert ext_hist[0]["unit_cost_base"] == "200.0000000000"
        assert ext_hist[0]["lot_origin"] == "BUY"
        assert ext_hist[0]["opening_txn_id"] == str(b2_res.transaction_id)
        assert Decimal(ext_hist[0]["fmv_2018_01_31_base"]) == Decimal("195.50")
        assert ext_hist[0]["sec_112a_eligible"] is True
        assert ext_hist[0]["sec_112a_provenance"] == "Verified transfer-out evidence record"

        audit_ext = (
            await s.execute(
                select(AuditEvent).where(
                    AuditEvent.event_type == "tax_lots_rebuilt",
                    AuditEvent.resource_id == str(res_ext.rebuild_run_id),
                )
            )
        ).scalar_one()
        assert audit_ext.action_metadata["external_transfers_out"] == ext_hist
