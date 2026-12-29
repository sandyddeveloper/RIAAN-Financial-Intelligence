"""PostgreSQL 18 integration tests for Task 3.2 Phase 2 posting, reversals, idempotency, audit, and projections."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from app.accounting.errors import (
    AccountingError,
    CurrencyMismatchError,
    DuplicateTransactionError,
    FeeJournalMismatchError,
    ImmutableRecordError,
    InsufficientPositionError,
    InvalidFinancialValueError,
    UnbalancedJournalError,
)
from app.accounting.services import (
    FeeInput,
    JournalLegInput,
    PostingService,
    PostTransactionCommand,
    ReversalService,
    ReverseTransactionCommand,
)
from app.core.audit import verify_audit_chain
from app.core.exceptions import NotFoundError
from app.db.models.accounting import (
    CashBalance,
    PositionSnapshot,
    Transaction,
    TransactionEntry,
    TransactionFee,
)
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.integration.test_accounting_schema_and_triggers import _seed_two_users_with_assets

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
_TODAY = date(2026, 12, 27)
_T_PLUS_1 = date(2026, 12, 28)


def _session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)


async def _post_deposit(
    factory: async_sessionmaker[AsyncSession],
    s: dict[str, UUID],
    *,
    amount: Decimal = Decimal("10000"),
    key: str = "dep-1",
    settlement_status: str = "CONFIRMED",
    settlement_date: date | None = _TODAY,
) -> UUID:
    async with factory() as session:
        async with session.begin():
            svc = PostingService(session)
            res = await svc.post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"],
                    portfolio_id=s["p1"],
                    account_id=s["a1"],
                    txn_type="DEPOSIT",
                    trade_date=_TODAY,
                    settlement_date=settlement_date,
                    settlement_status=settlement_status,
                    effective_at=_NOW,
                    currency="INR",
                    gross_amount=amount,
                    net_amount=amount,
                    is_external_cash_flow=True,
                    source_type="manual",
                    idempotency_key=key,
                    legs=(
                        JournalLegInput("CASH", "DEBIT", amount, "INR"),
                        JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", amount, "INR"),
                    ),
                )
            )
            return res.transaction_id


async def test_posting_buy_with_capitalized_and_expense_fees_projections_and_audit(
    db_engine: AsyncEngine,
) -> None:
    s = await _seed_two_users_with_assets(db_engine)
    factory = _session_factory(db_engine)

    await _post_deposit(factory, s, amount=Decimal("10000"), key="seed-cash")

    # Buy 10 INFY @ 500 + 20 capitalized brokerage + 5 STT tax -> total cash credit 5025.
    async with factory() as session:
        async with session.begin():
            svc = PostingService(session)
            res = await svc.post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"],
                    portfolio_id=s["p1"],
                    account_id=s["a1"],
                    txn_type="BUY",
                    trade_date=_TODAY,
                    settlement_date=_T_PLUS_1,
                    settlement_status="CONFIRMED",
                    effective_at=_NOW,
                    currency="INR",
                    gross_amount=Decimal("5000"),
                    net_amount=Decimal("5025"),
                    is_external_cash_flow=False,
                    source_type="manual",
                    idempotency_key="buy-infy-1",
                    legs=(
                        JournalLegInput(
                            "ASSET_POSITION",
                            "DEBIT",
                            Decimal("5020"),
                            "INR",
                            instrument_id=s["inst_inr"],
                            quantity=Decimal("10"),
                            unit_price=Decimal("500"),
                            capitalized_fee_amount=Decimal("20"),
                            capitalized_fee_base_amount=Decimal("20"),
                        ),
                        JournalLegInput("EXPENSE_TAX", "DEBIT", Decimal("5"), "INR"),
                        JournalLegInput("CASH", "CREDIT", Decimal("5025"), "INR"),
                    ),
                    fees=(
                        FeeInput("BROKERAGE", False, True, Decimal("20"), "INR", journal_entry_line_no=1),
                        FeeInput("STT", True, False, Decimal("5"), "INR", journal_entry_line_no=2),
                    ),
                )
            )
            assert res.total_fees == Decimal("20.000000")
            assert res.total_taxes == Decimal("5.000000")
            assert res.settlement_status == "CONFIRMED"
            assert res.settlement_date == _T_PLUS_1

    async with factory() as session:
        bal = (
            await session.execute(
                select(CashBalance).where(CashBalance.account_id == s["a1"], CashBalance.currency == "INR")
            )
        ).scalar_one()
        assert bal.settled_balance == Decimal("10000.000000")
        assert bal.unsettled_payable == Decimal("5025.000000")
        assert bal.unsettled_balance == Decimal("-5025.000000")
        assert bal.trade_date_balance == Decimal("4975.000000")
        assert bal.available_balance == Decimal("4975.000000")

        snap = (
            await session.execute(
                select(PositionSnapshot).where(
                    PositionSnapshot.account_id == s["a1"],
                    PositionSnapshot.instrument_id == s["inst_inr"],
                    PositionSnapshot.is_latest.is_(True),
                )
            )
        ).scalar_one()
        assert snap.quantity == Decimal("10.000000000000")
        assert snap.cost_basis_base == Decimal("5020.000000")
        assert snap.avg_cost_base == Decimal("502.0000000000")

        audit_res = await verify_audit_chain(session)
        assert audit_res.valid is True
        assert audit_res.total_events == 2


async def test_crypto_gas_fee_and_full_sell_sweeps_cost_basis_to_zero(db_engine: AsyncEngine) -> None:
    s = await _seed_two_users_with_assets(db_engine)
    factory = _session_factory(db_engine)

    # Acquire 1.0 ETH @ 200,000 INR.
    async with factory() as session:
        async with session.begin():
            await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"],
                    portfolio_id=s["p1"],
                    account_id=s["a1"],
                    txn_type="BUY",
                    trade_date=_TODAY,
                    settlement_date=_TODAY,
                    settlement_status="CONFIRMED",
                    effective_at=_NOW,
                    currency="INR",
                    gross_amount=Decimal("200000"),
                    net_amount=Decimal("200000"),
                    source_type="manual",
                    idempotency_key="buy-eth",
                    legs=(
                        JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("200000"), "INR", instrument_id=s["inst_eth"], quantity=Decimal("1")),
                        JournalLegInput("CASH", "CREDIT", Decimal("200000"), "INR"),
                    ),
                )
            )

    # Spend 0.002 ETH gas (cost 400, fair value 500 -> 100 realized gain).
    async with factory() as session:
        async with session.begin():
            await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"],
                    portfolio_id=s["p1"],
                    account_id=s["a1"],
                    txn_type="FEES",
                    trade_date=_TODAY,
                    settlement_date=_TODAY,
                    settlement_status="CONFIRMED",
                    effective_at=_NOW,
                    currency="INR",
                    gross_amount=Decimal("0"),
                    net_amount=Decimal("500"),
                    source_type="manual",
                    idempotency_key="eth-gas",
                    legs=(
                        JournalLegInput("EXPENSE_FEE", "DEBIT", Decimal("500"), "INR"),
                        JournalLegInput("ASSET_POSITION", "CREDIT", Decimal("400"), "INR", instrument_id=s["inst_eth"], quantity=Decimal("0.002")),
                        JournalLegInput("REALIZED_GAIN_LOSS", "CREDIT", Decimal("100"), "INR"),
                    ),
                    fees=(
                        FeeInput("NETWORK_GAS_FEE", False, False, Decimal("500"), "INR", journal_entry_line_no=1, fee_instrument_id=s["inst_eth"], fee_instrument_qty=Decimal("0.002")),
                    ),
                )
            )

    # Exit remaining 0.998 ETH -> cost basis sweeps to 0.000000; oversell fails cleanly.
    async with factory() as session:
        async with session.begin():
            await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"],
                    portfolio_id=s["p1"],
                    account_id=s["a1"],
                    txn_type="SELL",
                    trade_date=_TODAY,
                    settlement_date=_TODAY,
                    settlement_status="CONFIRMED",
                    effective_at=_NOW,
                    currency="INR",
                    gross_amount=Decimal("199600"),
                    net_amount=Decimal("199600"),
                    source_type="manual",
                    idempotency_key="sell-eth-all",
                    legs=(
                        JournalLegInput("CASH", "DEBIT", Decimal("199600"), "INR"),
                        JournalLegInput("ASSET_POSITION", "CREDIT", Decimal("199600"), "INR", instrument_id=s["inst_eth"], quantity=Decimal("0.998")),
                    ),
                )
            )

    async with factory() as session:
        snap = (
            await session.execute(
                select(PositionSnapshot).where(
                    PositionSnapshot.account_id == s["a1"],
                    PositionSnapshot.instrument_id == s["inst_eth"],
                    PositionSnapshot.is_latest.is_(True),
                )
            )
        ).scalar_one()
        assert snap.quantity == Decimal("0.000000000000")
        assert snap.cost_basis_base == Decimal("0.000000")

        with pytest.raises(InsufficientPositionError):
            async with factory() as s2:
                async with s2.begin():
                    await PostingService(s2).post_transaction(
                    PostTransactionCommand(
                        user_id=s["u1"],
                        portfolio_id=s["p1"],
                        account_id=s["a1"],
                        txn_type="SELL",
                        trade_date=_TODAY,
                        settlement_date=_TODAY,
                        settlement_status="CONFIRMED",
                        effective_at=_NOW,
                        currency="INR",
                        gross_amount=Decimal("100"),
                        net_amount=Decimal("100"),
                        source_type="manual",
                        idempotency_key="oversell-eth",
                        legs=(
                            JournalLegInput("CASH", "DEBIT", Decimal("100"), "INR"),
                            JournalLegInput("ASSET_POSITION", "CREDIT", Decimal("100"), "INR", instrument_id=s["inst_eth"], quantity=Decimal("0.001")),
                        ),
                    )
                )


async def test_validation_rejections_and_cross_user_isolation(db_engine: AsyncEngine) -> None:
    s = await _seed_two_users_with_assets(db_engine)
    factory = _session_factory(db_engine)

    # Unbalanced journal rejected.
    with pytest.raises(UnbalancedJournalError):
        async with factory() as session:
            async with session.begin():
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                        txn_type="DEPOSIT", trade_date=_TODAY, effective_at=_NOW,
                        currency="INR", gross_amount=Decimal("100"), net_amount=Decimal("100"),
                        is_external_cash_flow=True, source_type="manual", idempotency_key="bad-bal",
                        legs=(
                            JournalLegInput("CASH", "DEBIT", Decimal("100"), "INR"),
                            JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("90"), "INR"),
                        ),
                    )
                )

    # Wrong base_currency rejected.
    with pytest.raises(CurrencyMismatchError):
        async with factory() as session:
            async with session.begin():
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                        txn_type="DEPOSIT", trade_date=_TODAY, effective_at=_NOW,
                        currency="INR", gross_amount=Decimal("100"), net_amount=Decimal("100"),
                        source_type="manual", idempotency_key="bad-base",
                        legs=(
                            JournalLegInput("CASH", "DEBIT", Decimal("100"), "INR", base_currency="USD"),
                            JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("100"), "INR"),
                        ),
                    )
                )

    # Native currency mismatch rejected.
    with pytest.raises(UnbalancedJournalError):
        async with factory() as session:
            async with session.begin():
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                        txn_type="DEPOSIT", trade_date=_TODAY, effective_at=_NOW,
                        currency="INR", gross_amount=Decimal("100"), net_amount=Decimal("100"),
                        is_external_cash_flow=True, source_type="manual", idempotency_key="bad-nat",
                        legs=(
                            JournalLegInput("CASH", "DEBIT", Decimal("100"), "USD", fx_rate_to_base=Decimal("84"), base_amount=Decimal("8400")),
                            JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("8400"), "INR"),
                        ),
                    )
                )

    # Fee journal mismatch rejected.
    with pytest.raises(FeeJournalMismatchError):
        async with factory() as session:
            async with session.begin():
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                        txn_type="FEES", trade_date=_TODAY, effective_at=_NOW,
                        currency="INR", gross_amount=Decimal("10"), net_amount=Decimal("10"),
                        source_type="manual", idempotency_key="bad-fee",
                        legs=(
                            JournalLegInput("EXPENSE_FEE", "DEBIT", Decimal("10"), "INR"),
                            JournalLegInput("CASH", "CREDIT", Decimal("10"), "INR"),
                        ),
                        fees=(),
                    )
                )

    # Cross-user ownership rejection (u2 cannot post to u1's portfolio/account).
    with pytest.raises(NotFoundError):
        async with factory() as session:
            async with session.begin():
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=s["u2"], portfolio_id=s["p1"], account_id=s["a1"],
                        txn_type="DEPOSIT", trade_date=_TODAY, effective_at=_NOW,
                        currency="INR", gross_amount=Decimal("100"), net_amount=Decimal("100"),
                        source_type="manual", idempotency_key="x-user",
                        legs=(
                            JournalLegInput("CASH", "DEBIT", Decimal("100"), "INR"),
                            JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("100"), "INR"),
                        ),
                    )
                )


async def test_idempotency_replay_and_concurrent_posting(db_engine: AsyncEngine) -> None:
    s = await _seed_two_users_with_assets(db_engine)
    factory = _session_factory(db_engine)

    # Sequential idempotency replay returns original transaction without duplicating.
    tid1 = await _post_deposit(factory, s, amount=Decimal("500"), key="idem-seq")
    async with factory() as session:
        async with session.begin():
            res2 = await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                    txn_type="DEPOSIT", trade_date=_TODAY, settlement_date=_TODAY,
                    settlement_status="CONFIRMED", effective_at=_NOW,
                    currency="INR", gross_amount=Decimal("500"), net_amount=Decimal("500"),
                    is_external_cash_flow=True, source_type="manual", idempotency_key="idem-seq",
                    legs=(
                        JournalLegInput("CASH", "DEBIT", Decimal("500"), "INR"),
                        JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("500"), "INR"),
                    ),
                )
            )
            assert res2.idempotent_replay is True
            assert res2.transaction_id == tid1

    # Concurrent duplicate idempotency key requests -> exactly 1 succeeds, others replay.
    async def post_dup() -> tuple[UUID, bool]:
        async with factory() as session:
            async with session.begin():
                r = await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                        txn_type="DEPOSIT", trade_date=_TODAY, settlement_date=_TODAY,
                        settlement_status="CONFIRMED", effective_at=_NOW,
                        currency="INR", gross_amount=Decimal("200"), net_amount=Decimal("200"),
                        is_external_cash_flow=True, source_type="manual", idempotency_key="idem-conc",
                        legs=(
                            JournalLegInput("CASH", "DEBIT", Decimal("200"), "INR"),
                            JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("200"), "INR"),
                        ),
                    )
                )
                return r.transaction_id, r.idempotent_replay

    results = await asyncio.gather(post_dup(), post_dup(), post_dup())
    assert len({tid for tid, _ in results}) == 1
    assert sum(1 for _, replay in results if not replay) == 1

    # Concurrent distinct posts to same portfolio -> serialized cleanly with unique sequence_no.
    distinct_ids = await asyncio.gather(
        _post_deposit(factory, s, amount=Decimal("10"), key="c1"),
        _post_deposit(factory, s, amount=Decimal("20"), key="c2"),
        _post_deposit(factory, s, amount=Decimal("30"), key="c3"),
    )
    assert len(set(distinct_ids)) == 3
    async with factory() as session:
        bal = (
            await session.execute(select(CashBalance).where(CashBalance.account_id == s["a1"]))
        ).scalar_one()
        assert bal.settled_balance == Decimal("760.000000")


async def test_reversal_mirrors_fees_unsettled_cash_and_blocks_duplicates(db_engine: AsyncEngine) -> None:
    s = await _seed_two_users_with_assets(db_engine)
    factory = _session_factory(db_engine)

    await _post_deposit(factory, s, amount=Decimal("2000"), key="seed")

    # Post unsettled BUY with fee + UNCONFIRMED dividend.
    async with factory() as session:
        async with session.begin():
            buy_res = await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                    txn_type="BUY", trade_date=_TODAY, settlement_date=_T_PLUS_1,
                    settlement_status="CONFIRMED", effective_at=_NOW,
                    currency="INR", gross_amount=Decimal("1000"), net_amount=Decimal("1010"),
                    source_type="manual", idempotency_key="buy-rev",
                    legs=(
                        JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("1000"), "INR", instrument_id=s["inst_inr"], quantity=Decimal("2")),
                        JournalLegInput("EXPENSE_FEE", "DEBIT", Decimal("10"), "INR"),
                        JournalLegInput("CASH", "CREDIT", Decimal("1010"), "INR"),
                    ),
                    fees=(FeeInput("BROKERAGE", False, False, Decimal("10"), "INR", journal_entry_line_no=2),),
                )
            )
            div_res = await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                    txn_type="DIVIDEND", trade_date=_TODAY, settlement_date=None,
                    settlement_status="UNCONFIRMED", effective_at=_NOW,
                    currency="INR", gross_amount=Decimal("100"), net_amount=Decimal("100"),
                    source_type="manual", idempotency_key="div-rev",
                    legs=(
                        JournalLegInput("CASH", "DEBIT", Decimal("100"), "INR"),
                        JournalLegInput("INCOME_DIVIDEND", "CREDIT", Decimal("100"), "INR"),
                    ),
                )
            )

    # Reverse both transactions.
    async with factory() as session:
        async with session.begin():
            rev_buy = await ReversalService(session).reverse_transaction(
                ReverseTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], transaction_id=buy_res.transaction_id, notes="Wrong buy"
                )
            )
            assert rev_buy.is_reversal is True
            assert rev_buy.reverses_txn_id == buy_res.transaction_id
            assert rev_buy.settlement_status == "CONFIRMED"
            assert rev_buy.settlement_date == _T_PLUS_1

            rev_div = await ReversalService(session).reverse_transaction(
                ReverseTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], transaction_id=div_res.transaction_id, notes="Wrong div"
                )
            )
            assert rev_div.settlement_status == "UNCONFIRMED"
            assert rev_div.settlement_date is None

    async with factory() as session:
        bal = (await session.execute(select(CashBalance).where(CashBalance.account_id == s["a1"]))).scalar_one()
        assert bal.settled_balance == Decimal("2000.000000")
        assert bal.unsettled_payable == Decimal("0.000000")
        assert bal.unconfirmed_receivable == Decimal("0.000000")
        assert bal.trade_date_balance == Decimal("2000.000000")

        snap = (
            await session.execute(
                select(PositionSnapshot).where(
                    PositionSnapshot.account_id == s["a1"],
                    PositionSnapshot.instrument_id == s["inst_inr"],
                    PositionSnapshot.is_latest.is_(True),
                )
            )
        ).scalar_one()
        assert snap.quantity == Decimal("0.000000000000")

        # Duplicate reversal rejected.
        with pytest.raises(DuplicateTransactionError):
            async with factory() as s2:
                async with s2.begin():
                    await ReversalService(s2).reverse_transaction(
                        ReverseTransactionCommand(
                            user_id=s["u1"], portfolio_id=s["p1"], transaction_id=buy_res.transaction_id, notes="Again"
                        )
                    )

        # Reversal of reversal rejected.
        with pytest.raises(ImmutableRecordError):
            async with factory() as s2:
                async with s2.begin():
                    await ReversalService(s2).reverse_transaction(
                        ReverseTransactionCommand(
                            user_id=s["u1"], portfolio_id=s["p1"], transaction_id=rev_buy.transaction_id, notes="Reverse rev"
                        )
                    )

        # Original transaction remains untouched and immutable in PostgreSQL.
        with pytest.raises(DBAPIError, match="immutable"):
            async with factory() as s2:
                async with s2.begin():
                    await s2.execute(
                        text("UPDATE transactions SET notes = 'tamper' WHERE id = :id"),
                        {"id": buy_res.transaction_id},
                    )

        assert (await verify_audit_chain(session)).valid is True


async def test_rollback_after_injected_failure_leaves_zero_partial_state(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = await _seed_two_users_with_assets(db_engine)
    factory = _session_factory(db_engine)

    async def boom(*_args, **_kwargs) -> None:
        raise RuntimeError("injected projection failure")

    monkeypatch.setattr("app.accounting.services.posting_service.apply_ledger_projections", boom)

    with pytest.raises(RuntimeError, match="injected projection failure"):
        async with factory() as session:
            async with session.begin():
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                        txn_type="DEPOSIT", trade_date=_TODAY, settlement_date=_TODAY,
                        settlement_status="CONFIRMED", effective_at=_NOW,
                        currency="INR", gross_amount=Decimal("999"), net_amount=Decimal("999"),
                        is_external_cash_flow=True, source_type="manual", idempotency_key="boom-key",
                        legs=(
                            JournalLegInput("CASH", "DEBIT", Decimal("999"), "INR"),
                            JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("999"), "INR"),
                        ),
                    )
                )

    async with factory() as session:
        txn_cnt = (await session.execute(select(func.count()).select_from(Transaction))).scalar_one()
        entry_cnt = (await session.execute(select(func.count()).select_from(TransactionEntry))).scalar_one()
        fee_cnt = (await session.execute(select(func.count()).select_from(TransactionFee))).scalar_one()
        cash_cnt = (await session.execute(select(func.count()).select_from(CashBalance))).scalar_one()
        assert (txn_cnt, entry_cnt, fee_cnt, cash_cnt) == (0, 0, 0, 0)
        assert (await verify_audit_chain(session)).total_events == 0


async def test_explicit_dedup_hash_isolated_across_accounts_in_same_portfolio(
    db_engine: AsyncEngine,
) -> None:
    """Two accounts in the same portfolio using identical explicit dedup_hash must not collide or cross-replay."""
    s = await _seed_two_users_with_assets(db_engine)
    factory = _session_factory(db_engine)
    shared_explicit_hash = "b" * 64

    async with factory() as session:
        async with session.begin():
            r1 = await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                    txn_type="DEPOSIT", trade_date=_TODAY, settlement_date=_TODAY,
                    settlement_status="CONFIRMED", effective_at=_NOW,
                    currency="INR", gross_amount=Decimal("100"), net_amount=Decimal("100"),
                    is_external_cash_flow=True, source_type="manual", dedup_hash=shared_explicit_hash,
                    legs=(
                        JournalLegInput("CASH", "DEBIT", Decimal("100"), "INR"),
                        JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("100"), "INR"),
                    ),
                )
            )
            r2 = await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1_b"],
                    txn_type="DEPOSIT", trade_date=_TODAY, settlement_date=_TODAY,
                    settlement_status="CONFIRMED", effective_at=_NOW,
                    currency="INR", gross_amount=Decimal("250"), net_amount=Decimal("250"),
                    is_external_cash_flow=True, source_type="manual", dedup_hash=shared_explicit_hash,
                    legs=(
                        JournalLegInput("CASH", "DEBIT", Decimal("250"), "INR"),
                        JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("250"), "INR"),
                    ),
                )
            )
            assert r1.transaction_id != r2.transaction_id
            assert r1.idempotent_replay is False
            assert r2.idempotent_replay is False


async def test_wac_partial_disposals_realized_pnl_and_sell_reversal(db_engine: AsyncEngine) -> None:
    """Verify WAC partial sells (gain + loss), realized_pnl_cum_base, and exact reversal restoration."""
    s = await _seed_two_users_with_assets(db_engine)
    factory = _session_factory(db_engine)

    # Buy 10 INFY @ 500 + 20 capitalized fee = 5020 total cost (WAC = 502).
    async with factory() as session:
        async with session.begin():
            await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                    txn_type="BUY", trade_date=_TODAY, settlement_date=_TODAY,
                    settlement_status="CONFIRMED", effective_at=_NOW,
                    currency="INR", gross_amount=Decimal("5000"), net_amount=Decimal("5020"),
                    source_type="manual", idempotency_key="wac-buy",
                    legs=(
                        JournalLegInput(
                            "ASSET_POSITION", "DEBIT", Decimal("5020"), "INR",
                            instrument_id=s["inst_inr"], quantity=Decimal("10"),
                            capitalized_fee_amount=Decimal("20"), capitalized_fee_base_amount=Decimal("20"),
                        ),
                        JournalLegInput("CASH", "CREDIT", Decimal("5020"), "INR"),
                    ),
                    fees=(FeeInput("BROKERAGE", False, True, Decimal("20"), "INR", journal_entry_line_no=1),),
                )
            )

    # Partial sell 4 @ 600 = 2400 proceeds -> disposed WAC = 2008, realized gain = +392.
    async with factory() as session:
        async with session.begin():
            await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                    txn_type="SELL", trade_date=_TODAY, settlement_date=_TODAY,
                    settlement_status="CONFIRMED", effective_at=_NOW,
                    currency="INR", gross_amount=Decimal("2400"), net_amount=Decimal("2400"),
                    source_type="manual", idempotency_key="wac-sell-gain",
                    legs=(
                        JournalLegInput("CASH", "DEBIT", Decimal("2400"), "INR"),
                        JournalLegInput("ASSET_POSITION", "CREDIT", Decimal("2008"), "INR", instrument_id=s["inst_inr"], quantity=Decimal("4")),
                        JournalLegInput("REALIZED_GAIN_LOSS", "CREDIT", Decimal("392"), "INR"),
                    ),
                )
            )

    # Partial sell 2 @ 400 = 800 proceeds -> disposed WAC = 1004, realized loss = -204 (cum = 188).
    async with factory() as session:
        async with session.begin():
            sell_loss = await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                    txn_type="SELL", trade_date=_TODAY, settlement_date=_TODAY,
                    settlement_status="CONFIRMED", effective_at=_NOW,
                    currency="INR", gross_amount=Decimal("800"), net_amount=Decimal("800"),
                    source_type="manual", idempotency_key="wac-sell-loss",
                    legs=(
                        JournalLegInput("CASH", "DEBIT", Decimal("800"), "INR"),
                        JournalLegInput("REALIZED_GAIN_LOSS", "DEBIT", Decimal("204"), "INR"),
                        JournalLegInput("ASSET_POSITION", "CREDIT", Decimal("1004"), "INR", instrument_id=s["inst_inr"], quantity=Decimal("2")),
                    ),
                )
            )

    async with factory() as session:
        snap = (
            await session.execute(
                select(PositionSnapshot).where(
                    PositionSnapshot.account_id == s["a1"],
                    PositionSnapshot.instrument_id == s["inst_inr"],
                    PositionSnapshot.is_latest.is_(True),
                )
            )
        ).scalar_one()
        assert snap.quantity == Decimal("4.000000000000")
        assert snap.cost_basis_base == Decimal("2008.000000")
        assert snap.realized_pnl_cum_base == Decimal("188.000000")

    # Reverse the loss sell -> restores qty=6, cost_basis=3012, realized_pnl=392.
    async with factory() as session:
        async with session.begin():
            await ReversalService(session).reverse_transaction(
                ReverseTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], transaction_id=sell_loss.transaction_id, notes="Undo sell"
                )
            )

    async with factory() as session:
        snap = (
            await session.execute(
                select(PositionSnapshot).where(
                    PositionSnapshot.account_id == s["a1"],
                    PositionSnapshot.instrument_id == s["inst_inr"],
                    PositionSnapshot.is_latest.is_(True),
                )
            )
        ).scalar_one()
        assert snap.quantity == Decimal("6.000000000000")
        assert snap.cost_basis_base == Decimal("3012.000000")
        assert snap.realized_pnl_cum_base == Decimal("392.000000")


async def test_backdated_buy_and_sell_rebuild_chronological_snapshots(db_engine: AsyncEngine) -> None:
    """Backdated transactions must rebuild affected snapshots in (trade_date, sequence_no) order and preserve is_latest."""
    s = await _seed_two_users_with_assets(db_engine)
    factory = _session_factory(db_engine)

    d10 = date(2026, 12, 10)
    d15 = date(2026, 12, 15)
    d20 = date(2026, 12, 20)

    # Dec 10: Buy 10 @ 100 = 1000.
    async with factory() as session:
        async with session.begin():
            await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                    txn_type="BUY", trade_date=d10, settlement_date=d10,
                    settlement_status="CONFIRMED", effective_at=_NOW,
                    currency="INR", gross_amount=Decimal("1000"), net_amount=Decimal("1000"),
                    source_type="manual", idempotency_key="bd-10",
                    legs=(
                        JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("1000"), "INR", instrument_id=s["inst_inr"], quantity=Decimal("10")),
                        JournalLegInput("CASH", "CREDIT", Decimal("1000"), "INR"),
                    ),
                )
            )

    # Dec 20: Buy 5 @ 130 = 650 -> qty=15, cost=1650.
    async with factory() as session:
        async with session.begin():
            await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                    txn_type="BUY", trade_date=d20, settlement_date=d20,
                    settlement_status="CONFIRMED", effective_at=_NOW,
                    currency="INR", gross_amount=Decimal("650"), net_amount=Decimal("650"),
                    source_type="manual", idempotency_key="bd-20",
                    legs=(
                        JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("650"), "INR", instrument_id=s["inst_inr"], quantity=Decimal("5")),
                        JournalLegInput("CASH", "CREDIT", Decimal("650"), "INR"),
                    ),
                )
            )

    # Backdated Dec 15: Buy 3 @ 120 = 360 -> Dec 15=13/1360, Dec 20=18/2010 (is_latest=True ONLY on Dec 20).
    async with factory() as session:
        async with session.begin():
            await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                    txn_type="BUY", trade_date=d15, settlement_date=d15,
                    settlement_status="CONFIRMED", effective_at=_NOW,
                    currency="INR", gross_amount=Decimal("360"), net_amount=Decimal("360"),
                    source_type="manual", idempotency_key="bd-15-buy",
                    legs=(
                        JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("360"), "INR", instrument_id=s["inst_inr"], quantity=Decimal("3")),
                        JournalLegInput("CASH", "CREDIT", Decimal("360"), "INR"),
                    ),
                )
            )

    async with factory() as session:
        snaps = (
            await session.execute(
                select(PositionSnapshot)
                .where(PositionSnapshot.account_id == s["a1"], PositionSnapshot.instrument_id == s["inst_inr"])
                .order_by(PositionSnapshot.as_of_date.asc())
            )
        ).scalars().all()
        assert [(sn.as_of_date, sn.quantity, sn.cost_basis_base, sn.is_latest) for sn in snaps] == [
            (d10, Decimal("10.000000000000"), Decimal("1000.000000"), False),
            (d15, Decimal("13.000000000000"), Decimal("1360.000000"), False),
            (d20, Decimal("18.000000000000"), Decimal("2010.000000"), True),
        ]


async def test_integrity_error_classification_preserves_non_unique_db_failures(
    db_engine: AsyncEngine,
) -> None:
    """FK/CHECK IntegrityError must raise AccountingError, not DuplicateTransactionError."""
    s = await _seed_two_users_with_assets(db_engine)
    factory = _session_factory(db_engine)
    missing_import_id = uuid4()

    with pytest.raises(AccountingError) as exc_info:
        async with factory() as session:
            async with session.begin():
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                        txn_type="DEPOSIT", trade_date=_TODAY, settlement_date=_TODAY,
                        settlement_status="CONFIRMED", effective_at=_NOW,
                        currency="INR", gross_amount=Decimal("100"), net_amount=Decimal("100"),
                        is_external_cash_flow=True, source_type="manual", idempotency_key="fk-fail",
                        import_id=missing_import_id,
                        legs=(
                            JournalLegInput("CASH", "DEBIT", Decimal("100"), "INR"),
                            JournalLegInput("EXTERNAL_CAPITAL", "CREDIT", Decimal("100"), "INR"),
                        ),
                    )
                )
    assert not isinstance(exc_info.value, DuplicateTransactionError)


async def test_reversal_of_first_buy_recomputes_wac_across_intervening_buy_and_sell(
    db_engine: AsyncEngine,
) -> None:
    """Reversing an earlier BUY after intervening BUY + SELL must recompute WAC from corrected history."""
    s = await _seed_two_users_with_assets(db_engine)
    factory = _session_factory(db_engine)

    d1 = date(2026, 12, 10)
    d2 = date(2026, 12, 11)
    d3 = date(2026, 12, 12)

    # Buy 10 @ 10 = 100.
    async with factory() as session:
        async with session.begin():
            b1 = await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                    txn_type="BUY", trade_date=d1, settlement_date=d1,
                    settlement_status="CONFIRMED", effective_at=_NOW,
                    currency="INR", gross_amount=Decimal("100"), net_amount=Decimal("100"),
                    source_type="manual", idempotency_key="wac-b1",
                    legs=(
                        JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("100"), "INR", instrument_id=s["inst_inr"], quantity=Decimal("10")),
                        JournalLegInput("CASH", "CREDIT", Decimal("100"), "INR"),
                    ),
                )
            )

    # Buy 10 @ 20 = 200 -> 20 units, cost 300, WAC = 15.
    async with factory() as session:
        async with session.begin():
            await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                    txn_type="BUY", trade_date=d2, settlement_date=d2,
                    settlement_status="CONFIRMED", effective_at=_NOW,
                    currency="INR", gross_amount=Decimal("200"), net_amount=Decimal("200"),
                    source_type="manual", idempotency_key="wac-b2",
                    legs=(
                        JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("200"), "INR", instrument_id=s["inst_inr"], quantity=Decimal("10")),
                        JournalLegInput("CASH", "CREDIT", Decimal("200"), "INR"),
                    ),
                )
            )

    # Sell 5 at WAC 15 -> 15 units, cost 225.
    async with factory() as session:
        async with session.begin():
            await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                    txn_type="SELL", trade_date=d3, settlement_date=d3,
                    settlement_status="CONFIRMED", effective_at=_NOW,
                    currency="INR", gross_amount=Decimal("75"), net_amount=Decimal("75"),
                    source_type="manual", idempotency_key="wac-s1",
                    legs=(
                        JournalLegInput("CASH", "DEBIT", Decimal("75"), "INR"),
                        JournalLegInput("ASSET_POSITION", "CREDIT", Decimal("75"), "INR", instrument_id=s["inst_inr"], quantity=Decimal("5")),
                    ),
                )
            )

    # Reverse first BUY -> remaining economic history is Buy 10 @ 20, Sell 5 @ WAC 20 => 5 units, cost 100!
    async with factory() as session:
        async with session.begin():
            await ReversalService(session).reverse_transaction(
                ReverseTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], transaction_id=b1.transaction_id, notes="Reverse B1"
                )
            )

    async with factory() as session:
        snap = (
            await session.execute(
                select(PositionSnapshot).where(
                    PositionSnapshot.account_id == s["a1"],
                    PositionSnapshot.instrument_id == s["inst_inr"],
                    PositionSnapshot.is_latest.is_(True),
                )
            )
        ).scalar_one()
        assert snap.quantity == Decimal("5.000000000000")
        assert snap.cost_basis_base == Decimal("100.000000")
        assert snap.avg_cost_base == Decimal("20.0000000000")


async def test_balanced_but_semantically_invalid_buy_rejected_against_pg(
    db_engine: AsyncEngine,
) -> None:
    """Mathematically balanced BUY with REALIZED_GAIN_LOSS leg must be rejected."""
    s = await _seed_two_users_with_assets(db_engine)
    factory = _session_factory(db_engine)

    with pytest.raises(InvalidFinancialValueError, match="prohibits journal legs"):
        async with factory() as session:
            async with session.begin():
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                        txn_type="BUY", trade_date=_TODAY, settlement_date=_TODAY,
                        settlement_status="CONFIRMED", effective_at=_NOW,
                        currency="INR", gross_amount=Decimal("100"), net_amount=Decimal("100"),
                        source_type="manual", idempotency_key="bad-buy-rgl",
                        legs=(
                            JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("100"), "INR", instrument_id=s["inst_inr"], quantity=Decimal("1")),
                            JournalLegInput("CASH", "CREDIT", Decimal("80"), "INR"),
                            JournalLegInput("REALIZED_GAIN_LOSS", "CREDIT", Decimal("20"), "INR"),
                        ),
                    )
                )


async def test_adjustment_and_external_cash_flow_rules_against_pg(
    db_engine: AsyncEngine,
) -> None:
    """Verify ADJUSTMENT allowlist/notes and external cash-flow rules end-to-end against PostgreSQL."""
    s = await _seed_two_users_with_assets(db_engine)
    factory = _session_factory(db_engine)

    # Prohibited ADJUSTMENT using INCOME_DIVIDEND -> rejected.
    with pytest.raises(InvalidFinancialValueError, match="prohibits journal legs"):
        async with factory() as session:
            async with session.begin():
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                        txn_type="ADJUSTMENT", trade_date=_TODAY, settlement_date=_TODAY,
                        settlement_status="CONFIRMED", effective_at=_NOW,
                        currency="INR", gross_amount=Decimal("10"), net_amount=Decimal("10"),
                        is_external_cash_flow=False, source_type="adjustment", idempotency_key="bad-adj-inc",
                        notes="Invalid income adjust",
                        legs=(
                            JournalLegInput("CASH", "DEBIT", Decimal("10"), "INR"),
                            JournalLegInput("INCOME_DIVIDEND", "CREDIT", Decimal("10"), "INR"),
                        ),
                    )
                )

    # is_external_cash_flow=True on BUY -> rejected.
    with pytest.raises(InvalidFinancialValueError, match="is_external_cash_flow=False"):
        async with factory() as session:
            async with session.begin():
                await PostingService(session).post_transaction(
                    PostTransactionCommand(
                        user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                        txn_type="BUY", trade_date=_TODAY, settlement_date=_TODAY,
                        settlement_status="CONFIRMED", effective_at=_NOW,
                        currency="INR", gross_amount=Decimal("100"), net_amount=Decimal("100"),
                        is_external_cash_flow=True, source_type="manual", idempotency_key="bad-buy-cf",
                        legs=(
                            JournalLegInput("ASSET_POSITION", "DEBIT", Decimal("100"), "INR", instrument_id=s["inst_inr"], quantity=Decimal("1")),
                            JournalLegInput("CASH", "CREDIT", Decimal("100"), "INR"),
                        ),
                    )
                )

    # Valid ADJUSTMENT posts cleanly and updates cash projection.
    async with factory() as session:
        async with session.begin():
            res = await PostingService(session).post_transaction(
                PostTransactionCommand(
                    user_id=s["u1"], portfolio_id=s["p1"], account_id=s["a1"],
                    txn_type="ADJUSTMENT", trade_date=_TODAY, settlement_date=_TODAY,
                    settlement_status="CONFIRMED", effective_at=_NOW,
                    currency="INR", gross_amount=Decimal("10"), net_amount=Decimal("10"),
                    is_external_cash_flow=False, source_type="adjustment", idempotency_key="good-adj",
                    notes="Reconcile cash drift",
                    legs=(
                        JournalLegInput("CASH", "DEBIT", Decimal("10"), "INR"),
                        JournalLegInput("ADJUSTMENT_SUSPENSE", "CREDIT", Decimal("10"), "INR"),
                    ),
                )
            )
            assert res.txn_type == "ADJUSTMENT"
