"""PostgreSQL 18 integration tests for Stage 2 Normalization & Duplicate Detection."""

from __future__ import annotations

import json
import tempfile
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from app.accounting.services.commands import (
    JournalLegInput,
    PostTransactionCommand,
    ReverseTransactionCommand,
)
from app.accounting.services.ingestion_service import ImportFoundationService
from app.accounting.services.posting_service import PostingService
from app.accounting.services.reversal_service import ReversalService
from app.accounting.services.vault import EncryptedFileVault
from app.accounting.types import (
    EntryAccountType,
    EntryDirection,
    SettlementStatus,
    SourceType,
    TxnType,
)
from app.core.audit import verify_audit_chain
from app.core.crypto import SecretCipher
from app.core.security import hash_password
from app.db.models.accounting import (
    Account,
    AssetCategory,
    ExternalImport,
    FinancialInstrument,
    ImportRecord,
    InstrumentIdentifier,
    Portfolio,
    Transaction,
)
from app.db.models.user import User
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import TEST_FERNET_KEY

pytestmark = pytest.mark.integration


async def _seed_stage2_context(
    engine: AsyncEngine,
) -> tuple[UUID, UUID, UUID, UUID, str]:
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    user_id = uuid4()
    async with factory() as session:
        user = User(
            id=user_id,
            email=f"stage2-{user_id.hex[:8]}@riaan.local",
            password_hash=hash_password("Stage2StrongPass!9"),
            display_name="Stage 2 User",
            role="owner",
        )
        session.add(user)
        await session.flush()

        portfolio = Portfolio(
            user_id=user_id,
            name="Stage 2 Portfolio",
            base_currency="INR",
            is_default=True,
        )
        session.add(portfolio)
        await session.flush()

        account = Account(
            user_id=user_id,
            portfolio_id=portfolio.id,
            label="Groww Demat",
            account_type="demat_equity",
            institution_name="Groww",
            base_currency="INR",
        )
        session.add(account)

        cat = AssetCategory(
            code=f"IN_EQ_{user_id.hex[:6]}",
            name="Indian Equity",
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
            canonical_symbol=f"REL_{user_id.hex[:6]}",
            name="Reliance Industries",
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


async def test_stage2_parse_normalize_dedup_and_reversal_exclusion_pg(
    db_engine: AsyncEngine,
) -> None:
    user_id, portfolio_id, account_id, inst_id, isin = await _seed_stage2_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    cipher = SecretCipher(TEST_FERNET_KEY)

    with tempfile.TemporaryDirectory() as tmp_dir:
        vault = EncryptedFileVault(Path(tmp_dir) / "vault")

        # 1. Stage & parse a multi-kind CSV (BUY, DIVIDEND, SPLIT, holding_snapshot, cash_balance, unknown)
        csv_1 = (
            "date,type,isin,quantity,price,fees,taxes,order_id\n"
            f"2026-12-20,Buy,{isin},2,1000.00,10.00,2.00,EXT-BUY-1\n"
            f"2026-12-21,Dividend,{isin},0,0,0,0,\n"
            f"2026-12-22,Split,{isin},0,0,0,0,\n"
            f"2026-12-22,holding_snapshot,{isin},2,1000.00,0,0,\n"
            "2026-12-22,cash_balance,,0,0,0,0,\n"
            f"2026-12-22,MysteryType,{isin},1,10.00,0,0,\n"
        ).encode("utf-8")

        async with factory() as s:
            svc = ImportFoundationService(s, cipher=cipher, vault=vault)
            staged = await svc.stage_raw_upload(
                user_id=user_id,
                portfolio_id=portfolio_id,
                account_id=account_id,
                source_type="groww_csv",
                original_filename="stage2_mix.csv",
                mime_type="text/csv",
                statement_from=None,
                statement_to=None,
                raw_bytes=csv_1,
            )
            parsed = await svc.parse_and_normalize_import(
                user_id=user_id, portfolio_id=portfolio_id, import_id=staged.id
            )
            assert parsed.status == "VALIDATED"
            assert parsed.total_rows == 6
            assert parsed.valid_rows == 5
            assert parsed.duplicate_rows == 0
            assert parsed.error_rows == 1
            await s.commit()

        # Idempotent replay of parse_and_normalize_import & zero ledger mutations
        async with factory() as s:
            svc = ImportFoundationService(s, cipher=cipher, vault=vault)
            replay = await svc.parse_and_normalize_import(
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
            assert txns == []
            records = list(
                (
                    await s.execute(
                        select(ImportRecord)
                        .where(ImportRecord.import_id == staged.id)
                        .order_by(ImportRecord.row_number.asc())
                    )
                )
                .scalars()
                .all()
            )
            assert len(records) == 6
            assert records[0].record_kind == "transaction"
            assert records[0].status == "VALID"
            assert records[0].candidate_dedup_hash is not None
            assert json.loads(cipher.decrypt(records[0].raw_payload_encrypted))["order_id"] == "EXT-BUY-1"
            assert records[2].record_kind == "corporate_action"
            assert records[2].candidate_dedup_hash is None
            assert records[5].record_kind == "unknown"
            assert records[5].status == "INVALID"

        # 2. Post real ledger transactions (1 with external_ref_id, 1 without, 1 reversed)
        async with factory() as s:
            posting = PostingService(s)
            await posting.post_transaction(
                PostTransactionCommand(
                    user_id=user_id,
                    portfolio_id=portfolio_id,
                    account_id=account_id,
                    txn_type=TxnType.DEPOSIT,
                    trade_date=date(2026, 12, 1),
                    settlement_date=date(2026, 12, 1),
                    settlement_status=SettlementStatus.CONFIRMED,
                    effective_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
                    currency="INR",
                    gross_amount=Decimal("50000"),
                    net_amount=Decimal("50000"),
                    source_type=SourceType.MANUAL,
                    is_external_cash_flow=True,
                    idempotency_key=f"stage2-dep-{uuid4()}",
                    legs=(
                        JournalLegInput(
                            entry_account_type=EntryAccountType.CASH,
                            direction=EntryDirection.DEBIT,
                            amount=Decimal("50000"),
                            currency="INR",
                        ),
                        JournalLegInput(
                            entry_account_type=EntryAccountType.EXTERNAL_CAPITAL,
                            direction=EntryDirection.CREDIT,
                            amount=Decimal("50000"),
                            currency="INR",
                        ),
                    ),
                )
            )
            await posting.post_transaction(
                PostTransactionCommand(
                    user_id=user_id,
                    portfolio_id=portfolio_id,
                    account_id=account_id,
                    txn_type=TxnType.BUY,
                    trade_date=date(2026, 12, 10),
                    settlement_date=date(2026, 12, 11),
                    settlement_status=SettlementStatus.CONFIRMED,
                    effective_at=datetime(2026, 12, 10, tzinfo=timezone.utc),
                    currency="INR",
                    gross_amount=Decimal("2000"),
                    net_amount=Decimal("2000"),
                    source_type=SourceType.GROWW_CSV,
                    external_ref_id="LEDGER-REF-1",
                    idempotency_key=f"stage2-buy-{uuid4()}",
                    legs=(
                        JournalLegInput(
                            entry_account_type=EntryAccountType.ASSET_POSITION,
                            direction=EntryDirection.DEBIT,
                            amount=Decimal("2000"),
                            currency="INR",
                            instrument_id=inst_id,
                            quantity=Decimal("2"),
                            unit_price=Decimal("1000"),
                        ),
                        JournalLegInput(
                            entry_account_type=EntryAccountType.CASH,
                            direction=EntryDirection.CREDIT,
                            amount=Decimal("2000"),
                            currency="INR",
                        ),
                    ),
                )
            )
            # Reversed BUY should NOT trigger duplicate detection on re-import
            rev_target = await posting.post_transaction(
                PostTransactionCommand(
                    user_id=user_id,
                    portfolio_id=portfolio_id,
                    account_id=account_id,
                    txn_type=TxnType.BUY,
                    trade_date=date(2026, 12, 15),
                    settlement_date=date(2026, 12, 16),
                    settlement_status=SettlementStatus.CONFIRMED,
                    effective_at=datetime(2026, 12, 15, tzinfo=timezone.utc),
                    currency="INR",
                    gross_amount=Decimal("3000"),
                    net_amount=Decimal("3000"),
                    source_type=SourceType.GROWW_CSV,
                    external_ref_id="REV-REF-9",
                    idempotency_key=f"stage2-rev-{uuid4()}",
                    legs=(
                        JournalLegInput(
                            entry_account_type=EntryAccountType.ASSET_POSITION,
                            direction=EntryDirection.DEBIT,
                            amount=Decimal("3000"),
                            currency="INR",
                            instrument_id=inst_id,
                            quantity=Decimal("3"),
                            unit_price=Decimal("1000"),
                        ),
                        JournalLegInput(
                            entry_account_type=EntryAccountType.CASH,
                            direction=EntryDirection.CREDIT,
                            amount=Decimal("3000"),
                            currency="INR",
                        ),
                    ),
                )
            )
            await ReversalService(s).reverse_transaction(
                ReverseTransactionCommand(
                    user_id=user_id,
                    portfolio_id=portfolio_id,
                    transaction_id=rev_target.transaction_id,
                    notes="Mistakenly recorded buy",
                )
            )
            await s.commit()

        # 3. Parse a second CSV testing exact ref dup, partial-fill ref conflict, no-ref occurrence dup,
        # and reversed-txn exclusion
        csv_2 = (
            "date,type,isin,quantity,price,order_id\n"
            f"2026-12-10,Buy,{isin},2,1000.00,LEDGER-REF-1\n"
            f"2026-12-10,Buy,{isin},5,1000.00,LEDGER-REF-1\n"
            f"2026-12-10,Buy,{isin},2,1000.00,\n"
            f"2026-12-10,Buy,{isin},2,1000.00,\n"
            f"2026-12-15,Buy,{isin},3,1000.00,REV-REF-9\n"
        ).encode("utf-8")
        async with factory() as s:
            svc = ImportFoundationService(s, cipher=cipher, vault=vault)
            staged2 = await svc.stage_raw_upload(
                user_id=user_id,
                portfolio_id=portfolio_id,
                account_id=account_id,
                source_type="groww_csv",
                original_filename="stage2_dups.csv",
                mime_type="text/csv",
                statement_from=None,
                statement_to=None,
                raw_bytes=csv_2,
            )
            parsed2 = await svc.parse_and_normalize_import(
                user_id=user_id, portfolio_id=portfolio_id, import_id=staged2.id
            )
            assert parsed2.status == "VALIDATED"
            assert parsed2.duplicate_rows == 4
            assert parsed2.valid_rows == 1
            await s.commit()

        async with factory() as s:
            recs2 = list(
                (
                    await s.execute(
                        select(ImportRecord)
                        .where(ImportRecord.import_id == staged2.id)
                        .order_by(ImportRecord.row_number.asc())
                    )
                )
                .scalars()
                .all()
            )
            assert [r.status for r in recs2] == [
                "DUPLICATE_EXACT",     # LEDGER-REF-1 with matching economics
                "DUPLICATE_SUSPECTED", # LEDGER-REF-1 partial fill with conflicting qty -> requires review
                "DUPLICATE_EXACT",     # no-ref occurrence 1 <= E=1
                "DUPLICATE_SUSPECTED", # no-ref occurrence 2 > E=1
                "VALID",               # REV-REF-9 was reversed -> excluded from dedup!
            ]
            imp_row = await s.get(ExternalImport, staged2.id)
            assert imp_row is not None and imp_row.status == "VALIDATED"
            assert (await verify_audit_chain(s)).valid is True
