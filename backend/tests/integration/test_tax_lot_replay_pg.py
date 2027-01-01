"""PostgreSQL 18 integration tests for Phase A1.2 Ordinary FIFO Replay Engine."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from app.accounting.errors import InsufficientPositionError
from app.accounting.services.commands import (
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

        # 8. Oversell / folio isolation test: Folio B has 0 units; a disposal in Folio B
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
