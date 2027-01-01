"""PostgreSQL 18 integration tests for Stage 3 Selective Batch Commit & 3-Way Reconciliation."""

from __future__ import annotations

import tempfile
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from app.accounting.errors import InsufficientPositionError, InvalidFinancialValueError
from app.accounting.services.commands import (
    JournalLegInput,
    PostTransactionCommand,
    ReverseTransactionCommand,
)
from app.accounting.services.import_commit_service import (
    DuplicateDecisionInput,
    ImportCommitService,
)
from app.accounting.services.ingestion_service import ImportFoundationService
from app.accounting.services.posting_service import PostingService
from app.accounting.services.reconciliation_service import (
    ExternalReconciliationInput,
    ReconciliationService,
)
from app.accounting.services.reversal_service import ReversalService
from app.accounting.services.vault import EncryptedFileVault
from app.accounting.types import (
    EntryAccountType,
    EntryDirection,
    SettlementStatus,
    SourceType,
    TxnType,
)
from app.core.crypto import SecretCipher
from app.core.exceptions import ConflictError
from app.core.security import hash_password
from app.db.models.accounting import (
    Account,
    AssetCategory,
    FinancialInstrument,
    ImportRecord,
    InstrumentIdentifier,
    Portfolio,
    Transaction,
)
from app.db.models.audit import AuditEvent
from app.db.models.user import User
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import TEST_FERNET_KEY

pytestmark = pytest.mark.integration


async def _seed_stage3_context(
    engine: AsyncEngine,
) -> tuple[UUID, UUID, UUID, UUID, str]:
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    user_id = uuid4()
    async with factory() as session:
        session.add(
            User(
                id=user_id,
                email=f"stage3-{user_id.hex[:8]}@riaan.local",
                password_hash=hash_password("Stage3StrongPass!9"),
                display_name="Stage 3 User",
                role="owner",
            )
        )
        await session.flush()

        portfolio = Portfolio(
            user_id=user_id,
            name="Stage 3 Portfolio",
            base_currency="INR",
            is_default=True,
        )
        session.add(portfolio)
        await session.flush()

        account = Account(
            user_id=user_id,
            portfolio_id=portfolio.id,
            label="Groww Demat S3",
            account_type="demat_equity",
            institution_name="Groww",
            base_currency="INR",
        )
        session.add(account)

        cat = AssetCategory(
            code=f"IN_EQ_S3_{user_id.hex[:6]}",
            name="Indian Equity S3",
            asset_group="equity",
            default_allows_fractional=False,
            default_quantity_scale=0,
            default_valuation_basis="market_close",
            default_stale_hours=24,
        )
        session.add(cat)
        await session.flush()

        inst = FinancialInstrument(
            category_id=cat.id,
            canonical_symbol=f"TCS_{user_id.hex[:6]}",
            name="TCS Limited",
            exchange_code="NSE",
            currency="INR",
            allows_fractional=False,
            quantity_scale=0,
            valuation_basis="market_close",
        )
        session.add(inst)
        await session.flush()

        isin = f"INE{user_id.hex[:9].upper()}"
        session.add(
            InstrumentIdentifier(
                instrument_id=inst.id,
                id_type="isin",
                id_value=isin,
                effective_from=date(2000, 1, 1),
                is_primary=True,
            )
        )
        await session.commit()
        return user_id, portfolio.id, account.id, inst.id, isin


async def test_stage3_selective_commit_rollback_and_3way_reconciliation_pg(
    db_engine: AsyncEngine,
) -> None:
    user_id, portfolio_id, account_id, inst_id, isin = await _seed_stage3_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    cipher = SecretCipher(TEST_FERNET_KEY)

    with tempfile.TemporaryDirectory() as tmp_dir:
        vault = EncryptedFileVault(Path(tmp_dir) / "vault")

        # 1. Stage & parse a batch with DEPOSIT, BUY, DIVIDEND, SPLIT (CA), holding_snapshot, and unknown (INVALID).
        csv_1 = (
            "date,type,isin,quantity,price,amount,order_id\n"
            "2026-12-01,Deposit,,,0,50000.00,DEP-1\n"
            f"2026-12-10,Buy,{isin},5,2000.00,,BUY-1\n"
            f"2026-12-15,Dividend,{isin},0,0,250.00,DIV-1\n"
            f"2026-12-16,Split,{isin},0,0,0,\n"
            f"2026-12-20,holding_snapshot,{isin},5,2000.00,,\n"
            f"2026-12-20,MysteryUnknown,{isin},1,10.00,,\n"
        ).encode("utf-8")

        async with factory() as s:
            ing = ImportFoundationService(s, cipher=cipher, vault=vault)
            staged = await ing.stage_raw_upload(
                user_id=user_id,
                portfolio_id=portfolio_id,
                account_id=account_id,
                source_type="groww_csv",
                original_filename="stage3_commit.csv",
                mime_type="text/csv",
                statement_from=None,
                statement_to=None,
                raw_bytes=csv_1,
            )
            await ing.parse_and_normalize_import(
                user_id=user_id, portfolio_id=portfolio_id, import_id=staged.id
            )
            await s.commit()

        # Commit batch: 3 committable rows posted, 1 INVALID -> PARTIALLY_FAILED.
        async with factory() as s:
            commit_svc = ImportCommitService(s)
            committed = await commit_svc.commit_import_batch(
                user_id=user_id, portfolio_id=portfolio_id, import_id=staged.id
            )
            assert committed.status == "PARTIALLY_FAILED"
            assert committed.committed_rows == 3
            assert committed.error_rows == 1
            await s.commit()

        # Idempotent repeat commit does not post duplicates.
        async with factory() as s:
            commit_svc = ImportCommitService(s)
            replay = await commit_svc.commit_import_batch(
                user_id=user_id, portfolio_id=portfolio_id, import_id=staged.id
            )
            assert replay.idempotent_replay is True
            txns = list(
                (
                    await s.execute(
                        select(Transaction).where(Transaction.portfolio_id == portfolio_id)
                    )
                )
                .scalars()
                .all()
            )
            assert len(txns) == 3

        # 2. All-or-nothing rollback: a batch with valid Deposit + failing oversell must commit ZERO txns.
        csv_fail = (
            "date,type,isin,quantity,price,amount,order_id\n"
            "2026-12-21,Deposit,,,0,1000.00,DEP-FAIL-ROLLBACK\n"
            f"2026-12-21,Sell,{isin},999,2000.00,,SELL-OVER\n"
        ).encode("utf-8")
        async with factory() as s:
            ing = ImportFoundationService(s, cipher=cipher, vault=vault)
            staged_fail = await ing.stage_raw_upload(
                user_id=user_id,
                portfolio_id=portfolio_id,
                account_id=account_id,
                source_type="groww_csv",
                original_filename="stage3_rollback.csv",
                mime_type="text/csv",
                statement_from=None,
                statement_to=None,
                raw_bytes=csv_fail,
            )
            await ing.parse_and_normalize_import(
                user_id=user_id, portfolio_id=portfolio_id, import_id=staged_fail.id
            )
            await s.commit()

        async with factory() as s:
            with pytest.raises(InsufficientPositionError):
                await ImportCommitService(s).commit_import_batch(
                    user_id=user_id, portfolio_id=portfolio_id, import_id=staged_fail.id
                )
            await s.rollback()

        async with factory() as s:
            txns_after = list(
                (
                    await s.execute(
                        select(Transaction).where(Transaction.portfolio_id == portfolio_id)
                    )
                )
                .scalars()
                .all()
            )
            assert len(txns_after) == 3  # DEP-FAIL-ROLLBACK was rolled back too!

        # 3. DUPLICATE_SUSPECTED decision workflow (skip -> SKIPPED_BY_USER).
        csv_sus = (
            "date,type,isin,quantity,price,order_id\n"
            f"2026-12-10,Buy,{isin},6,2000.00,BUY-1\n"
        ).encode("utf-8")
        async with factory() as s:
            ing = ImportFoundationService(s, cipher=cipher, vault=vault)
            staged_sus = await ing.stage_raw_upload(
                user_id=user_id,
                portfolio_id=portfolio_id,
                account_id=account_id,
                source_type="groww_csv",
                original_filename="stage3_sus.csv",
                mime_type="text/csv",
                statement_from=None,
                statement_to=None,
                raw_bytes=csv_sus,
            )
            await ing.parse_and_normalize_import(
                user_id=user_id, portfolio_id=portfolio_id, import_id=staged_sus.id
            )
            await s.commit()

        async with factory() as s:
            sus_rec = (
                await s.execute(
                    select(ImportRecord).where(ImportRecord.import_id == staged_sus.id)
                )
            ).scalar_one()
            assert sus_rec.status == "DUPLICATE_SUSPECTED"
            with pytest.raises(InvalidFinancialValueError):
                await ImportCommitService(s).commit_import_batch(
                    user_id=user_id, portfolio_id=portfolio_id, import_id=staged_sus.id
                )
            res_skip = await ImportCommitService(s).commit_import_batch(
                user_id=user_id,
                portfolio_id=portfolio_id,
                import_id=staged_sus.id,
                suspected_decisions={
                    sus_rec.id: DuplicateDecisionInput(
                        action="skip", reason="Partial fill already recorded manually"
                    )
                },
            )
            assert res_skip.status == "COMMITTED"
            assert res_skip.committed_rows == 0
            await s.commit()

        # 4. 3-Way Reconciliation Engine: MATCHED, WITHIN_TOLERANCE, DISCREPANCY_OPEN, and constrained resolution.
        # Ledger state: 5 shares of TCS, cash = 50000 - 10000 + 250 = 40250 INR.
        async with factory() as s:
            recon = ReconciliationService(s)
            run1 = await recon.run_reconciliation(
                user_id=user_id,
                portfolio_id=portfolio_id,
                items=[
                    ExternalReconciliationInput(
                        reconciliation_scope="HOLDING_QTY",
                        source_side="broker_statement",
                        statement_date=date(2026, 12, 31),
                        external_value=Decimal("5"),
                        account_id=account_id,
                        instrument_id=inst_id,
                        unit_or_currency="SHARES",
                    ),
                    ExternalReconciliationInput(
                        reconciliation_scope="CASH_BALANCE",
                        source_side="broker_statement",
                        statement_date=date(2026, 12, 31),
                        external_value=Decimal("40250.01"),
                        account_id=account_id,
                        unit_or_currency="INR",
                    ),
                    ExternalReconciliationInput(
                        reconciliation_scope="CASH_BALANCE",
                        source_side="cas_cams",
                        statement_date=date(2026, 12, 31),
                        external_value=Decimal("40350.00"),
                        account_id=account_id,
                        unit_or_currency="INR",
                    ),
                ],
            )
            assert [r.status for r in run1] == [
                "MATCHED",
                "WITHIN_TOLERANCE",
                "DISCREPANCY_OPEN",
            ]
            discrepancy_id = run1[2].id
            await s.commit()

        # Resolve discrepancy via RESOLVED_BY_ADJUSTMENT (+100 INR cash)
        async with factory() as s:
            recon = ReconciliationService(s)
            resolved = await recon.resolve_discrepancy(
                user_id=user_id,
                portfolio_id=portfolio_id,
                record_id=discrepancy_id,
                resolution_status="RESOLVED_BY_ADJUSTMENT",
                resolution_notes="Confirmed bank interest credit not in broker feed",
                adjustment_amount=Decimal("100.00"),
                adjustment_currency="INR",
                adjustment_direction="INCREASE",
            )
            assert resolved.status == "RESOLVED_BY_ADJUSTMENT"
            assert resolved.resolution_txn_id is not None

            # Second resolution attempt must fail with ConflictError (409).
            with pytest.raises(ConflictError):
                await recon.resolve_discrepancy(
                    user_id=user_id,
                    portfolio_id=portfolio_id,
                    record_id=discrepancy_id,
                    resolution_status="ACCEPTED_VARIANCE",
                    resolution_notes="Should not overwrite",
                )
            await s.commit()

        # Re-running reconciliation with same run_key_sha256 must NOT overwrite RESOLVED_BY_ADJUSTMENT.
        async with factory() as s:
            recon = ReconciliationService(s)
            run2 = await recon.run_reconciliation(
                user_id=user_id,
                portfolio_id=portfolio_id,
                items=[
                    ExternalReconciliationInput(
                        reconciliation_scope="CASH_BALANCE",
                        source_side="cas_cams",
                        statement_date=date(2026, 12, 31),
                        external_value=Decimal("40350.00"),
                        account_id=account_id,
                        unit_or_currency="INR",
                    )
                ],
            )
            assert len(run2) == 1
            assert run2[0].id == discrepancy_id
            assert run2[0].status == "RESOLVED_BY_ADJUSTMENT"
            await s.commit()

        # 5. Stage 3 Rev 1: Historical cash as_of_date, MISSING_IN_EXTERNAL, FOLIO_MISMATCH,
        # COST_BASIS native/missing-FX + FIFO_VS_WAC, and commit-time fuzzy duplicate recheck.
        async with factory() as s:
            recon = ReconciliationService(s)
            rev1_runs = await recon.run_reconciliation(
                user_id=user_id,
                portfolio_id=portfolio_id,
                items=[
                    # Historical cash on 2026-12-05 (only 50000 deposit existed; excludes 12-10 buy & 12-31 adj)
                    ExternalReconciliationInput(
                        reconciliation_scope="CASH_BALANCE",
                        source_side="broker_statement",
                        statement_date=date(2026, 12, 5),
                        external_value=Decimal("50000.00"),
                        account_id=account_id,
                        unit_or_currency="INR",
                    ),
                    ExternalReconciliationInput(
                        reconciliation_scope="MISSING_IN_EXTERNAL",
                        source_side="broker_statement",
                        statement_date=date(2026, 12, 31),
                        external_value=None,
                        account_id=account_id,
                        instrument_id=inst_id,
                        unit_or_currency="SHARES",
                    ),
                    ExternalReconciliationInput(
                        reconciliation_scope="FOLIO_MISMATCH",
                        source_side="cas_cams",
                        statement_date=date(2026, 12, 31),
                        external_value=Decimal("5"),
                        account_id=account_id,
                        instrument_id=inst_id,
                        external_position_key="FOLIO-WRONG-99",
                        unit_or_currency="SHARES",
                    ),
                    ExternalReconciliationInput(
                        reconciliation_scope="COST_BASIS",
                        source_side="broker_statement",
                        statement_date=date(2026, 12, 31),
                        external_value=Decimal("10000.00"),
                        account_id=account_id,
                        instrument_id=inst_id,
                        unit_or_currency="INR",
                        external_cost_basis_method="FIFO",
                    ),
                    ExternalReconciliationInput(
                        reconciliation_scope="COST_BASIS",
                        source_side="broker_statement",
                        statement_date=date(2026, 12, 31),
                        external_value=Decimal("120.00"),
                        account_id=account_id,
                        instrument_id=inst_id,
                        unit_or_currency="USD",
                    ),
                ],
            )
            assert rev1_runs[0].status == "MATCHED"
            assert rev1_runs[0].ledger_value == Decimal("50000.000000000000")
            assert rev1_runs[1].status == "DISCREPANCY_OPEN"
            assert rev1_runs[1].ledger_value == Decimal("5.000000000000")
            assert rev1_runs[1].external_value == Decimal("0.000000000000")
            assert rev1_runs[2].status == "DISCREPANCY_OPEN"
            assert rev1_runs[2].ledger_value == Decimal("5.000000000000")
            assert rev1_runs[2].folio_verification_status == "UNVERIFIED"
            assert rev1_runs[3].status == "MATCHED"
            assert rev1_runs[3].methodology_difference == "FIFO_VS_WAC"
            assert rev1_runs[4].status == "DISCREPANCY_OPEN"
            assert rev1_runs[4].ledger_value is None
            assert rev1_runs[4].fx_status == "MISSING_FX"
            await s.commit()

        # Commit-time fuzzy duplicate revalidation: two near-duplicate imports staged before either commits.
        csv_a = (
            "date,type,isin,quantity,price,order_id\n"
            f"2026-12-28,Buy,{isin},1,2000.00,FUZZY-A\n"
        ).encode("utf-8")
        csv_b = (
            "date,type,isin,quantity,price,currency,order_id\n"
            f"2026-12-29,Buy,{isin},1,2000.00,INR,FUZZY-B\n"
        ).encode("utf-8")
        async with factory() as s:
            ing = ImportFoundationService(s, cipher=cipher, vault=vault)
            st_a = await ing.stage_raw_upload(
                user_id=user_id,
                portfolio_id=portfolio_id,
                account_id=account_id,
                source_type="groww_csv",
                original_filename="fuzzy_a.csv",
                mime_type="text/csv",
                statement_from=None,
                statement_to=None,
                raw_bytes=csv_a,
            )
            await ing.parse_and_normalize_import(
                user_id=user_id, portfolio_id=portfolio_id, import_id=st_a.id
            )
            st_b = await ing.stage_raw_upload(
                user_id=user_id,
                portfolio_id=portfolio_id,
                account_id=account_id,
                source_type="generic_csv",
                original_filename="fuzzy_b.csv",
                mime_type="text/csv",
                statement_from=None,
                statement_to=None,
                raw_bytes=csv_b,
            )
            await ing.parse_and_normalize_import(
                user_id=user_id, portfolio_id=portfolio_id, import_id=st_b.id
            )
            await s.commit()

        async with factory() as s:
            c_a = await ImportCommitService(s).commit_import_batch(
                user_id=user_id, portfolio_id=portfolio_id, import_id=st_a.id
            )
            assert c_a.status == "COMMITTED"
            assert c_a.committed_rows == 1
            await s.commit()

        async with factory() as s:
            c_b = await ImportCommitService(s).commit_import_batch(
                user_id=user_id, portfolio_id=portfolio_id, import_id=st_b.id
            )
            assert c_b.status == "VALIDATED"
            assert c_b.committed_rows == 0
            assert c_b.duplicate_rows == 1
            rec_b = (
                await s.execute(
                    select(ImportRecord).where(ImportRecord.import_id == st_b.id)
                )
            ).scalar_one()
            assert rec_b.status == "DUPLICATE_SUSPECTED"
            await s.commit()

        # 6. Stage 3 Rev 2: In-batch near-duplicate detection within ONE import & historical reversal netting.
        csv_in_batch = (
            "date,type,isin,quantity,price,order_id\n"
            f"2026-12-25,Buy,{isin},1,2000.00,INB-1\n"
            f"2026-12-26,Buy,{isin},1,2000.00,INB-2\n"
        ).encode("utf-8")
        async with factory() as s:
            ing = ImportFoundationService(s, cipher=cipher, vault=vault)
            st_inb = await ing.stage_raw_upload(
                user_id=user_id,
                portfolio_id=portfolio_id,
                account_id=account_id,
                source_type="groww_csv",
                original_filename="in_batch_fuzzy.csv",
                mime_type="text/csv",
                statement_from=None,
                statement_to=None,
                raw_bytes=csv_in_batch,
            )
            await ing.parse_and_normalize_import(
                user_id=user_id, portfolio_id=portfolio_id, import_id=st_inb.id
            )
            await s.commit()

        async with factory() as s:
            c_inb = await ImportCommitService(s).commit_import_batch(
                user_id=user_id, portfolio_id=portfolio_id, import_id=st_inb.id
            )
            assert c_inb.status == "VALIDATED"
            assert c_inb.committed_rows == 0
            assert c_inb.duplicate_rows == 1
            recs_inb = list(
                (
                    await s.execute(
                        select(ImportRecord)
                        .where(ImportRecord.import_id == st_inb.id)
                        .order_by(ImportRecord.row_number.asc())
                    )
                )
                .scalars()
                .all()
            )
            assert [r.status for r in recs_inb] == ["VALID", "DUPLICATE_SUSPECTED"]
            await s.commit()

        # Reversal effective today (after 2026-12-03): 2026-12-04 keeps 52500, while today nets to 50000.
        async with factory() as s:
            dep_tmp = await PostingService(s).post_transaction(
                PostTransactionCommand(
                    user_id=user_id,
                    portfolio_id=portfolio_id,
                    account_id=account_id,
                    txn_type=TxnType.DEPOSIT,
                    trade_date=date(2026, 12, 3),
                    settlement_date=date(2026, 12, 3),
                    settlement_status=SettlementStatus.CONFIRMED,
                    effective_at=datetime(2026, 12, 3, tzinfo=timezone.utc),
                    currency="INR",
                    gross_amount=Decimal("2500.00"),
                    net_amount=Decimal("2500.00"),
                    is_external_cash_flow=True,
                    source_type=SourceType.MANUAL,
                    idempotency_key=f"rev-hist-{uuid4()}",
                    legs=(
                        JournalLegInput(
                            entry_account_type=EntryAccountType.CASH,
                            direction=EntryDirection.DEBIT,
                            amount=Decimal("2500.00"),
                            currency="INR",
                        ),
                        JournalLegInput(
                            entry_account_type=EntryAccountType.EXTERNAL_CAPITAL,
                            direction=EntryDirection.CREDIT,
                            amount=Decimal("2500.00"),
                            currency="INR",
                        ),
                    ),
                )
            )
            rev_res = await ReversalService(s).reverse_transaction(
                ReverseTransactionCommand(
                    user_id=user_id,
                    portfolio_id=portfolio_id,
                    transaction_id=dep_tmp.transaction_id,
                    notes="Reverse temporary deposit",
                )
            )
            rev_txn = await s.get(Transaction, rev_res.transaction_id)
            assert rev_txn is not None
            rev_eff_date = rev_txn.effective_at.astimezone(timezone.utc).date()

            acct = await s.get(Account, account_id)
            assert acct is not None
            # Realistic masked ref alone must remain UNVERIFIED, never MISMATCH.
            acct.external_ref_masked = "****1234"
            await s.flush()

            pre_and_masked = await ReconciliationService(s).run_reconciliation(
                user_id=user_id,
                portfolio_id=portfolio_id,
                items=[
                    ExternalReconciliationInput(
                        reconciliation_scope="CASH_BALANCE",
                        source_side="broker_statement",
                        statement_date=date(2026, 12, 4),
                        external_value=Decimal("52500.00"),
                        account_id=account_id,
                        unit_or_currency="INR",
                    ),
                    ExternalReconciliationInput(
                        reconciliation_scope="FOLIO_MISMATCH",
                        source_side="cas_cams",
                        statement_date=date(2026, 12, 30),
                        external_value=Decimal("5"),
                        account_id=account_id,
                        instrument_id=inst_id,
                        external_position_key="FOLIO-1234",
                        unit_or_currency="SHARES",
                    ),
                ],
            )
            assert pre_and_masked[0].status == "MATCHED"
            assert pre_and_masked[0].ledger_value == Decimal("52500.000000000000")
            assert pre_and_masked[1].folio_verification_status == "UNVERIFIED"

            # Now set full folio metadata and verify MISMATCH + post-reversal cash netting.
            acct.metadata_json = {"folio": "FOLIO-REAL-1"}
            await s.flush()

            post_and_mismatch = await ReconciliationService(s).run_reconciliation(
                user_id=user_id,
                portfolio_id=portfolio_id,
                items=[
                    ExternalReconciliationInput(
                        reconciliation_scope="CASH_BALANCE",
                        source_side="broker_statement",
                        statement_date=rev_eff_date,
                        external_value=Decimal("38350.00"),
                        account_id=account_id,
                        unit_or_currency="INR",
                    ),
                    ExternalReconciliationInput(
                        reconciliation_scope="FOLIO_MISMATCH",
                        source_side="cas_cams",
                        statement_date=date(2026, 12, 29),
                        external_value=Decimal("5"),
                        account_id=account_id,
                        instrument_id=inst_id,
                        external_position_key="FOLIO-OTHER-2",
                        unit_or_currency="SHARES",
                    ),
                ],
            )
            assert post_and_mismatch[0].status == "MATCHED"
            assert post_and_mismatch[0].ledger_value == Decimal("38350.000000000000")
            assert post_and_mismatch[1].folio_verification_status == "MISMATCH"
            await s.commit()

        async with factory() as s:
            event_types = {
                e.event_type
                for e in (
                    await s.execute(
                        select(AuditEvent).where(AuditEvent.actor_id == user_id)
                    )
                )
                .scalars()
                .all()
            }
            assert {
                "import_duplicate_decision",
                "import_batch_committed",
                "reconciliation_run_completed",
                "reconciliation_resolved",
            }.issubset(event_types)
