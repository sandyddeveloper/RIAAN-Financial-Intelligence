"""PostgreSQL 18 integration tests for Phase A2.3 Sync Orchestration, Precedence & Symbol Resolution."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from app.accounting.errors import PriceTypeConflictError, QuoteTieBreakConflictError
from app.accounting.repositories.market_data import MarketDataRepository
from app.accounting.schemas.market_data import IngestPriceRequest
from app.accounting.schemas.market_data_providers import ProviderCapabilities
from app.accounting.services.market_data_providers import (
    AmbiguousIdentifierError,
    InstrumentSymbolResolver,
    KeyringSecretCipher,
    MarketDataSyncService,
    NormalizedFxQuote,
    NormalizedPriceQuote,
    ProviderDataValidationError,
    ProviderHealthReport,
    ProviderSymbolNotFoundError,
    ProviderTransientError,
)
from app.accounting.services.market_data_service import MarketDataService
from app.core.exceptions import ConflictError
from app.core.security import hash_password
from app.db.models.accounting import (
    AssetCategory,
    CurrencyExchangeRate,
    FinancialInstrument,
    InstrumentIdentifier,
    MarketDataSyncRun,
    PriceHistory,
)
from app.db.models.connections import DataProvider
from app.db.models.user import User
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


class _FakeAdapter:
    def __init__(
        self,
        *,
        provider_code: str,
        prices: list[NormalizedPriceQuote] | None = None,
        fx: list[NormalizedFxQuote] | None = None,
        fail_times: int = 0,
    ) -> None:
        self._code = provider_code
        self._prices = prices or []
        self._fx = fx or []
        self._fail_times = fail_times
        self.calls = 0

    @property
    def provider_code(self) -> str:
        return self._code

    @property
    def provider_version(self) -> str:
        return "1.0.0-test"

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_prices=True,
            supports_fx=True,
            supported_asset_groups=["equity"],
            supported_intervals=["1D"],
            supported_price_types=["EOD_CLOSE", "SPOT"],
            max_batch_symbols=50,
            max_lookback_days=365,
        )

    async def fetch_prices(
        self,
        *,
        provider_id: UUID,
        symbols: dict[UUID, str],
        from_date: date,
        to_date: date,
        api_key: str | None = None,
    ) -> list[NormalizedPriceQuote]:
        self.calls += 1
        if self.calls <= self._fail_times:
            raise ProviderTransientError("simulated upstream 503", status_code=503)
        return self._prices

    async def fetch_fx_rates(
        self,
        *,
        provider_id: UUID,
        pairs: list[tuple[str, str]],
        from_date: date,
        to_date: date,
        api_key: str | None = None,
    ) -> list[NormalizedFxQuote]:
        self.calls += 1
        return self._fx

    async def health_check(self, *, api_key: str | None = None) -> ProviderHealthReport:
        return ProviderHealthReport(
            provider_code=self._code,
            is_available=True,
            circuit_state="closed",
            auth_status="not_required",
            last_success_at=None,
            last_failure_at=None,
            checked_at=datetime.now(timezone.utc),
        )


async def _seed_a23_context(
    engine: AsyncEngine,
) -> tuple[UUID, UUID, str, UUID, UUID]:
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    uid = uuid4()
    prov_code = f"A23_{uid.hex[:8]}"
    async with factory() as s:
        s.add(
            User(
                id=uid,
                email=f"a23-{uid.hex[:8]}@riaan.local",
                password_hash=hash_password("A23SyncPass!9"),
                display_name="A23 User",
                role="owner",
            )
        )
        prov = DataProvider(
            code=prov_code,
            name="A23 Test Provider",
            category="free",
            base_url="https://api.example.com",
            requires_auth=False,
            rate_limit_rpm=60,
            circuit_state="closed",
            capabilities_json={
                "supports_prices": True,
                "supports_fx": True,
                "supports_historical_backfill": True,
                "supported_asset_groups": ["equity"],
                "supported_intervals": ["1D"],
                "supported_price_types": ["EOD_CLOSE", "SPOT"],
                "max_batch_symbols": 50,
                "max_lookback_days": 365,
            },
        )
        cat = AssetCategory(
            code=f"IN_EQ_A23_{uid.hex[:6]}",
            name="Indian Equity A23",
            asset_group="equity",
            default_allows_fractional=False,
            default_quantity_scale=0,
            default_valuation_basis="market_close",
            default_stale_hours=24,
        )
        s.add_all([prov, cat])
        await s.flush()

        inst1 = FinancialInstrument(
            category_id=cat.id,
            canonical_symbol=f"TCS_{uid.hex[:6]}",
            name="TCS A23",
            exchange_code="NSE",
            currency="INR",
            country_code="IN",
            allows_fractional=False,
            quantity_scale=0,
            valuation_basis="market_close",
        )
        inst2 = FinancialInstrument(
            category_id=cat.id,
            canonical_symbol=f"INFY_{uid.hex[:6]}",
            name="INFY A23",
            exchange_code="NSE",
            currency="INR",
            country_code="IN",
            allows_fractional=False,
            quantity_scale=0,
            valuation_basis="market_close",
        )
        s.add_all([inst1, inst2])
        await s.commit()
    return uid, prov.id, prov_code, inst1.id, inst2.id


async def test_a23_quote_precedence_nav_conflict_and_null_safe_tie_breaking_pg(
    db_engine: AsyncEngine,
) -> None:
    _, prov_id, prov_code, inst1_id, inst2_id = await _seed_a23_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    ts = datetime(2025, 3, 1, 10, 0, tzinfo=timezone.utc)
    f_t1 = datetime(2025, 3, 1, 10, 5, tzinfo=timezone.utc)
    f_t2 = datetime(2025, 3, 1, 10, 10, tzinfo=timezone.utc)

    async with factory() as s:
        repo = MarketDataRepository(s)

        # 1. SPOT -> EOD_CLOSE upgrades; EOD_CLOSE -> SPOT skips
        _, st1 = await repo.upsert_price_with_status(
            PriceHistory(
                instrument_id=inst1_id,
                provider_id=prov_id,
                price_date=date(2025, 3, 1),
                price_timestamp=ts,
                interval="1D",
                price_type="SPOT",
                is_adjusted=False,
                close_price=Decimal("100"),
                currency="INR",
                fetched_at=f_t1,
            )
        )
        assert st1 == "inserted"

        _, st2 = await repo.upsert_price_with_status(
            PriceHistory(
                instrument_id=inst1_id,
                provider_id=prov_id,
                price_date=date(2025, 3, 1),
                price_timestamp=ts,
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("101"),
                currency="INR",
                fetched_at=f_t1,
            )
        )
        assert st2 == "updated"

        saved_eod, st3 = await repo.upsert_price_with_status(
            PriceHistory(
                instrument_id=inst1_id,
                provider_id=prov_id,
                price_date=date(2025, 3, 1),
                price_timestamp=ts,
                interval="1D",
                price_type="SPOT",
                is_adjusted=False,
                close_price=Decimal("99"),
                currency="INR",
                fetched_at=f_t2,
            )
        )
        assert st3 == "skipped"
        assert saved_eod.price_type == "EOD_CLOSE"
        assert saved_eod.close_price == Decimal("101")

        # 2. NAV vs EOD_CLOSE conflict
        with pytest.raises(PriceTypeConflictError):
            await repo.upsert_price_with_status(
                PriceHistory(
                    instrument_id=inst1_id,
                    provider_id=prov_id,
                    price_date=date(2025, 3, 1),
                    price_timestamp=ts,
                    interval="1D",
                    price_type="NAV",
                    is_adjusted=False,
                    close_price=Decimal("101"),
                    currency="INR",
                    fetched_at=f_t2,
                )
            )

        # 3. Null-safe equal-priority tie-breaking (all 4 mandatory cases) on inst2_id
        # Case A: Both checksums NULL, identical payload, equal fetched_at -> skipped
        _, c_ins = await repo.upsert_price_with_status(
            PriceHistory(
                instrument_id=inst2_id,
                provider_id=prov_id,
                price_date=date(2025, 3, 1),
                price_timestamp=ts,
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("200"),
                currency="INR",
                fetched_at=f_t1,
                checksum_sha256=None,
            )
        )
        assert c_ins == "inserted"

        _, c_same = await repo.upsert_price_with_status(
            PriceHistory(
                instrument_id=inst2_id,
                provider_id=prov_id,
                price_date=date(2025, 3, 1),
                price_timestamp=ts,
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("200"),
                currency="INR",
                fetched_at=f_t1,
                checksum_sha256=None,
            )
        )
        assert c_same == "skipped"

        # Case B: Both checksums NULL, different payload, equal fetched_at -> QuoteTieBreakConflictError
        with pytest.raises(QuoteTieBreakConflictError):
            await repo.upsert_price_with_status(
                PriceHistory(
                    instrument_id=inst2_id,
                    provider_id=prov_id,
                    price_date=date(2025, 3, 1),
                    price_timestamp=ts,
                    interval="1D",
                    price_type="EOD_CLOSE",
                    is_adjusted=False,
                    close_price=Decimal("205"),
                    currency="INR",
                    fetched_at=f_t1,
                    checksum_sha256=None,
                )
            )

        # Case C: Different non-null checksums, equal fetched_at -> QuoteTieBreakConflictError
        with pytest.raises(QuoteTieBreakConflictError):
            await repo.upsert_price_with_status(
                PriceHistory(
                    instrument_id=inst2_id,
                    provider_id=prov_id,
                    price_date=date(2025, 3, 1),
                    price_timestamp=ts,
                    interval="1D",
                    price_type="EOD_CLOSE",
                    is_adjusted=False,
                    close_price=Decimal("210"),
                    currency="INR",
                    fetched_at=f_t1,
                    checksum_sha256="b" * 64,
                )
            )

        # Case D: Identical/updated payload, different fetched_at -> newer updates, older skips
        updated_newer, c_newer = await repo.upsert_price_with_status(
            PriceHistory(
                instrument_id=inst2_id,
                provider_id=prov_id,
                price_date=date(2025, 3, 1),
                price_timestamp=ts,
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("202"),
                currency="INR",
                fetched_at=f_t2,
            )
        )
        assert c_newer == "updated"
        assert updated_newer.close_price == Decimal("202")

        _, c_older = await repo.upsert_price_with_status(
            PriceHistory(
                instrument_id=inst2_id,
                provider_id=prov_id,
                price_date=date(2025, 3, 1),
                price_timestamp=ts,
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("199"),
                currency="INR",
                fetched_at=f_t1,
            )
        )
        assert c_older == "skipped"

        # 4. MarketDataService.ingest_price ignores caller checksum and writes canonical digest
        out, _ = await MarketDataService(s).ingest_price_with_status(
            req=IngestPriceRequest(
                instrument_id=inst2_id,
                provider_code=prov_code,
                price_date=date(2025, 3, 2),
                price_timestamp=ts + timedelta(days=1),
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("300"),
                currency="INR",
                fetched_at=f_t2,
                checksum_sha256="f" * 64,  # unverified caller checksum must be ignored
            )
        )
        assert out.checksum_sha256 != "f" * 64
        await s.commit()


async def test_a23_effective_date_identifier_resolution_and_ambiguity_pg(
    db_engine: AsyncEngine,
) -> None:
    _, _, _, inst1_id, inst2_id = await _seed_a23_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as s:
        old_sym = f"OLD_{inst1_id.hex[:6]}"
        new_sym = f"NEW_{inst1_id.hex[:6]}"
        dup_sym = f"DUP_{inst1_id.hex[:6]}"
        s.add_all(
            [
                InstrumentIdentifier(
                    instrument_id=inst1_id,
                    id_type="nse_symbol",
                    id_value=old_sym,
                    effective_from=date(2020, 1, 1),
                    effective_to=date(2023, 12, 31),
                ),
                InstrumentIdentifier(
                    instrument_id=inst1_id,
                    id_type="nse_symbol",
                    id_value=new_sym,
                    effective_from=date(2024, 1, 1),
                    effective_to=None,
                ),
            ]
        )
        await s.commit()

        resolver = InstrumentSymbolResolver(s)
        m_old = await resolver.resolve_external_symbols(
            instrument_ids=[inst1_id],
            preferred_id_types=("nse_symbol",),
            as_of_date=date(2022, 6, 1),
        )
        assert m_old == {inst1_id: old_sym}

        m_new = await resolver.resolve_external_symbols(
            instrument_ids=[inst1_id],
            preferred_id_types=("nse_symbol",),
            as_of_date=date(2025, 1, 1),
        )
        assert m_new == {inst1_id: new_sym}

        # Missing identifier on inst2 fails closed
        with pytest.raises(ProviderSymbolNotFoundError):
            await resolver.resolve_external_symbols(
                instrument_ids=[inst2_id],
                preferred_id_types=("nse_symbol",),
                as_of_date=date(2025, 1, 1),
            )

        # Overlapping active identifier for inst1 on 2025-01-01 fails closed
        s.add(
            InstrumentIdentifier(
                instrument_id=inst1_id,
                id_type="nse_symbol",
                id_value=dup_sym,
                effective_from=date(2024, 6, 1),
                effective_to=None,
            )
        )
        await s.commit()
        with pytest.raises(AmbiguousIdentifierError):
            await resolver.resolve_external_symbols(
                instrument_ids=[inst1_id],
                preferred_id_types=("nse_symbol",),
                as_of_date=date(2025, 1, 1),
            )

        # Same external symbol on two different instruments with overlapping effective dates fails closed
        shared_isin = f"INE{inst1_id.hex[:9].upper()}"
        s.add(
            InstrumentIdentifier(
                instrument_id=inst2_id,
                id_type="isin",
                id_value=shared_isin,
                effective_from=date(2020, 1, 1),
            )
        )
        s.add(
            InstrumentIdentifier(
                instrument_id=inst1_id,
                id_type="isin",
                id_value=shared_isin,
                effective_from=date(2021, 1, 1),
            )
        )
        await s.commit()
        with pytest.raises(AmbiguousIdentifierError):
            await resolver.resolve_instrument_id(
                id_type="isin",
                id_value=shared_isin,
                as_of_date=date(2025, 1, 1),
            )


async def test_a23_sync_orchestration_idempotency_recovery_and_failure_audit_pg(
    db_engine: AsyncEngine,
) -> None:
    uid, prov_id, prov_code, inst1_id, inst2_id = await _seed_a23_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    keyring = KeyringSecretCipher({1: Fernet.generate_key().decode("utf-8")}, primary_version=1)
    svc = MarketDataSyncService(factory, keyring=keyring)

    async with factory() as s:
        s.add_all(
            [
                InstrumentIdentifier(
                    instrument_id=inst1_id,
                    id_type="nse_symbol",
                    id_value=f"TCS_{inst1_id.hex[:6]}",
                    effective_from=date(2020, 1, 1),
                ),
                InstrumentIdentifier(
                    instrument_id=inst2_id,
                    id_type="nse_symbol",
                    id_value=f"INFY_{inst2_id.hex[:6]}",
                    effective_from=date(2020, 1, 1),
                ),
                # Stale RUNNING run (heartbeat 10m ago) must be recovered to FAILED
                MarketDataSyncRun(
                    user_id=uid,
                    provider_id=prov_id,
                    run_type="PRICES",
                    status="RUNNING",
                    requested_count=1,
                    request_sha256="c" * 64,
                    started_at=datetime.now(timezone.utc) - timedelta(minutes=10),
                    heartbeat_at=datetime.now(timezone.utc) - timedelta(minutes=10),
                ),
            ]
        )
        await s.commit()

    ts = datetime(2025, 3, 5, 10, 0, tzinfo=timezone.utc)
    fetched = datetime(2025, 3, 5, 10, 5, tzinfo=timezone.utc)
    adapter = _FakeAdapter(
        provider_code=prov_code,
        prices=[
            NormalizedPriceQuote(
                instrument_id=inst1_id,
                provider_id=prov_id,
                price_date=date(2025, 3, 5),
                price_timestamp=ts,
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("3500"),
                currency="INR",
                fetched_at=fetched,
            ),
            NormalizedPriceQuote(
                instrument_id=inst2_id,
                provider_id=prov_id,
                price_date=date(2025, 3, 5),
                price_timestamp=ts,
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("1600"),
                currency="INR",
                fetched_at=fetched,
            ),
        ],
        fx=[
            NormalizedFxQuote(
                base_currency="USD",
                quote_currency="INR",
                rate=Decimal("84.25"),
                rate_date=date(2025, 3, 5),
                rate_timestamp=ts,
                rate_type="REFERENCE_EOD",
                provider_id=prov_id,
                fetched_at=fetched,
            )
        ],
        fail_times=1,  # transient 503 on first attempt, succeeds on retry
    )

    # Concurrent identical idempotency_key requests: one executes, one replays cleanly
    r1, r2 = await asyncio.gather(
        svc.sync_prices(
            user_id=uid,
            adapter=adapter,
            instrument_ids=[inst1_id, inst2_id],
            preferred_id_types=("nse_symbol",),
            from_date=date(2025, 3, 5),
            to_date=date(2025, 3, 5),
            idempotency_key="a23-idem-1",
        ),
        svc.sync_prices(
            user_id=uid,
            adapter=adapter,
            instrument_ids=[inst1_id, inst2_id],
            preferred_id_types=("nse_symbol",),
            from_date=date(2025, 3, 5),
            to_date=date(2025, 3, 5),
            idempotency_key="a23-idem-1",
        ),
    )
    assert r1.sync_run_id == r2.sync_run_id
    assert {r1.idempotent_replay, r2.idempotent_replay} == {False, True}

    # Reusing idempotency_key with different params -> 409 Conflict
    with pytest.raises(ConflictError):
        await svc.sync_prices(
            user_id=uid,
            adapter=adapter,
            instrument_ids=[inst1_id],
            preferred_id_types=("nse_symbol",),
            from_date=date(2025, 3, 5),
            to_date=date(2025, 3, 5),
            idempotency_key="a23-idem-1",
        )

    # FX sync
    fx_res = await svc.sync_fx_rates(
        user_id=uid,
        adapter=adapter,
        fx_pairs=[("USD", "INR")],
        from_date=date(2025, 3, 5),
        to_date=date(2025, 3, 5),
        idempotency_key="a23-fx-1",
    )
    assert fx_res.status == "COMPLETED"
    assert fx_res.ingested_count == 1

    # Fail-fast failure persists FAILED audit record in independent transaction
    bad_adapter = _FakeAdapter(
        provider_code=prov_code,
        prices=[
            NormalizedPriceQuote(
                instrument_id=inst1_id,
                provider_id=prov_id,
                price_date=date(2025, 3, 6),
                price_timestamp=ts + timedelta(days=1),
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("3550"),
                currency="USD",  # mismatches inst1 INR currency -> CurrencyMismatchError
                fetched_at=fetched,
            )
        ],
    )
    with pytest.raises(Exception):
        await svc.sync_prices(
            user_id=uid,
            adapter=bad_adapter,
            instrument_ids=[inst1_id],
            preferred_id_types=("nse_symbol",),
            from_date=date(2025, 3, 6),
            to_date=date(2025, 3, 6),
            idempotency_key="a23-fail-fast",
            fail_fast=True,
        )

    async with factory() as s:
        runs = list(
            (
                await s.execute(
                    select(MarketDataSyncRun).where(MarketDataSyncRun.provider_id == prov_id)
                )
            )
            .scalars()
            .all()
        )
        statuses = {r.idempotency_key: r.status for r in runs}
        assert statuses[None] == "FAILED"  # recovered stale run
        assert statuses["a23-idem-1"] == "COMPLETED"
        assert statuses["a23-fx-1"] == "COMPLETED"
        assert statuses["a23-fail-fast"] == "FAILED"

        fx_rows = (
            await s.execute(
                select(CurrencyExchangeRate).where(CurrencyExchangeRate.provider_id == prov_id)
            )
        ).scalars().all()
        assert len(fx_rows) == 1


async def test_a23_rev1_scope_validation_id_types_hash_heartbeat_and_duplicates_pg(
    db_engine: AsyncEngine,
) -> None:
    uid, prov_id, prov_code, inst1_id, inst2_id = await _seed_a23_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    keyring = KeyringSecretCipher({1: Fernet.generate_key().decode("utf-8")}, primary_version=1)
    svc = MarketDataSyncService(
        factory,
        keyring=keyring,
        stale_run_seconds=0.12,
        heartbeat_interval_seconds=0.04,
    )

    async with factory() as s:
        s.add_all(
            [
                InstrumentIdentifier(
                    instrument_id=inst1_id,
                    id_type="nse_symbol",
                    id_value=f"TCSR1_{inst1_id.hex[:6]}",
                    effective_from=date(2020, 1, 1),
                ),
                InstrumentIdentifier(
                    instrument_id=inst1_id,
                    id_type="isin",
                    id_value=f"INE{inst1_id.hex[:9].upper()}",
                    effective_from=date(2020, 1, 1),
                ),
            ]
        )
        await s.commit()

    ts = datetime(2025, 4, 1, 10, 0, tzinfo=timezone.utc)
    fetched = datetime(2025, 4, 1, 10, 5, tzinfo=timezone.utc)

    # 1. Unexpected instrument ID rejected & never persisted
    unreq_adapter = _FakeAdapter(
        provider_code=prov_code,
        prices=[
            NormalizedPriceQuote(
                instrument_id=inst2_id,  # inst2 was NOT requested
                provider_id=prov_id,
                price_date=date(2025, 4, 1),
                price_timestamp=ts,
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("500"),
                currency="INR",
                fetched_at=fetched,
            )
        ],
    )
    with pytest.raises(ProviderDataValidationError):
        await svc.sync_prices(
            user_id=uid,
            adapter=unreq_adapter,
            instrument_ids=[inst1_id],
            preferred_id_types=("nse_symbol",),
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 1),
        )

    # 2. Out-of-range price_date rejected & never persisted
    oob_adapter = _FakeAdapter(
        provider_code=prov_code,
        prices=[
            NormalizedPriceQuote(
                instrument_id=inst1_id,
                provider_id=prov_id,
                price_date=date(2025, 4, 5),  # outside 2025-04-01..2025-04-02
                price_timestamp=ts + timedelta(days=4),
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("500"),
                currency="INR",
                fetched_at=fetched,
            )
        ],
    )
    with pytest.raises(ProviderDataValidationError):
        await svc.sync_prices(
            user_id=uid,
            adapter=oob_adapter,
            instrument_ids=[inst1_id],
            preferred_id_types=("nse_symbol",),
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 2),
        )

    # 3. Unexpected FX pair rejected & never persisted
    bad_fx_adapter = _FakeAdapter(
        provider_code=prov_code,
        fx=[
            NormalizedFxQuote(
                base_currency="EUR",  # EUR/INR was NOT requested
                quote_currency="INR",
                rate=Decimal("90"),
                rate_date=date(2025, 4, 1),
                rate_timestamp=ts,
                rate_type="REFERENCE_EOD",
                provider_id=prov_id,
                fetched_at=fetched,
            )
        ],
    )
    with pytest.raises(ProviderDataValidationError):
        await svc.sync_fx_rates(
            user_id=uid,
            adapter=bad_fx_adapter,
            fx_pairs=[("USD", "INR")],
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 1),
        )

    # 4. Duplicate quote identity in single response rejected
    dup_adapter = _FakeAdapter(
        provider_code=prov_code,
        prices=[
            NormalizedPriceQuote(
                instrument_id=inst1_id,
                provider_id=prov_id,
                price_date=date(2025, 4, 1),
                price_timestamp=ts,
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("500"),
                currency="INR",
                fetched_at=fetched,
            ),
            NormalizedPriceQuote(
                instrument_id=inst1_id,
                provider_id=prov_id,
                price_date=date(2025, 4, 1),
                price_timestamp=ts,
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("505"),
                currency="INR",
                fetched_at=fetched,
            ),
        ],
    )
    with pytest.raises(ProviderDataValidationError):
        await svc.sync_prices(
            user_id=uid,
            adapter=dup_adapter,
            instrument_ids=[inst1_id],
            preferred_id_types=("nse_symbol",),
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 1),
        )

    async with factory() as s:
        assert (
            await s.execute(select(PriceHistory).where(PriceHistory.provider_id == prov_id))
        ).scalars().all() == []
        assert (
            await s.execute(
                select(CurrencyExchangeRate).where(CurrencyExchangeRate.provider_id == prov_id)
            )
        ).scalars().all() == []

    # 5. Multi-date sync + active heartbeat survival past stale_run_seconds + preferred_id_types hash
    class _SlowMultiDateAdapter(_FakeAdapter):
        async def fetch_prices(self, **kwargs):  # type: ignore[override]
            await asyncio.sleep(0.22)  # > stale_run_seconds (0.12s), kept alive by 0.04s heartbeat
            return await super().fetch_prices(**kwargs)

    slow_multi = _SlowMultiDateAdapter(
        provider_code=prov_code,
        prices=[
            NormalizedPriceQuote(
                instrument_id=inst1_id,
                provider_id=prov_id,
                price_date=date(2025, 4, 1),
                price_timestamp=ts,
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("510"),
                currency="INR",
                fetched_at=fetched,
            ),
            NormalizedPriceQuote(
                instrument_id=inst1_id,
                provider_id=prov_id,
                price_date=date(2025, 4, 2),
                price_timestamp=ts + timedelta(days=1),
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("520"),
                currency="INR",
                fetched_at=fetched,
            ),
        ],
    )
    fast_fx = _FakeAdapter(
        provider_code=prov_code,
        fx=[
            NormalizedFxQuote(
                base_currency="USD",
                quote_currency="INR",
                rate=Decimal("84.50"),
                rate_date=date(2025, 4, 1),
                rate_timestamp=ts,
                rate_type="REFERENCE_EOD",
                provider_id=prov_id,
                fetched_at=fetched,
            )
        ],
    )

    async def _delayed_concurrent_fx():
        await asyncio.sleep(0.14)  # starts after stale_run_seconds while slow_multi is still fetching
        return await svc.sync_fx_rates(
            user_id=uid,
            adapter=fast_fx,
            fx_pairs=[("USD", "INR")],
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 1),
        )

    res_multi, res_fx = await asyncio.gather(
        svc.sync_prices(
            user_id=uid,
            adapter=slow_multi,
            instrument_ids=[inst1_id],
            preferred_id_types=("nse_symbol",),
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 2),
            idempotency_key="a23-r1-multi",
        ),
        _delayed_concurrent_fx(),
    )
    assert res_multi.status == "COMPLETED"
    assert res_multi.requested_count == 2
    assert res_multi.ingested_count == 2
    assert res_fx.status == "COMPLETED"

    # Reusing same idempotency_key with different preferred_id_types -> 409 Conflict
    with pytest.raises(ConflictError):
        await svc.sync_prices(
            user_id=uid,
            adapter=slow_multi,
            instrument_ids=[inst1_id],
            preferred_id_types=("isin",),
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 2),
            idempotency_key="a23-r1-multi",
        )


async def test_a23_rev2_timestamp_date_mismatch_preflight_heartbeat_and_quote_counts_pg(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid, prov_id, prov_code, inst1_id, inst2_id = await _seed_a23_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    keyring = KeyringSecretCipher({1: Fernet.generate_key().decode("utf-8")}, primary_version=1)
    svc = MarketDataSyncService(
        factory,
        keyring=keyring,
        stale_run_seconds=0.12,
        heartbeat_interval_seconds=0.04,
    )

    async with factory() as s:
        s.add_all(
            [
                InstrumentIdentifier(
                    instrument_id=inst1_id,
                    id_type="nse_symbol",
                    id_value=f"TCSR2_{inst1_id.hex[:6]}",
                    effective_from=date(2020, 1, 1),
                ),
                InstrumentIdentifier(
                    instrument_id=inst2_id,
                    id_type="nse_symbol",
                    id_value=f"INFYR2_{inst2_id.hex[:6]}",
                    effective_from=date(2020, 1, 1),
                ),
            ]
        )
        await s.commit()

    ts_apr = datetime(2025, 4, 1, 10, 0, tzinfo=timezone.utc)
    ts_may = datetime(2025, 5, 15, 10, 0, tzinfo=timezone.utc)
    fetched = datetime(2025, 4, 1, 10, 5, tzinfo=timezone.utc)

    # 1. Price timestamp date != declared price_date rejected & never persisted
    bad_ts_price = _FakeAdapter(
        provider_code=prov_code,
        prices=[
            NormalizedPriceQuote(
                instrument_id=inst1_id,
                provider_id=prov_id,
                price_date=date(2025, 4, 1),
                price_timestamp=ts_may,  # 2025-05-15 != 2025-04-01
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("500"),
                currency="INR",
                fetched_at=fetched,
            )
        ],
    )
    with pytest.raises(ProviderDataValidationError):
        await svc.sync_prices(
            user_id=uid,
            adapter=bad_ts_price,
            instrument_ids=[inst1_id],
            preferred_id_types=("nse_symbol",),
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 1),
        )

    # 2. FX rate_timestamp date != declared rate_date rejected & never persisted
    bad_ts_fx = _FakeAdapter(
        provider_code=prov_code,
        fx=[
            NormalizedFxQuote(
                base_currency="USD",
                quote_currency="INR",
                rate=Decimal("84.00"),
                rate_date=date(2025, 4, 1),
                rate_timestamp=ts_may,  # 2025-05-15 != 2025-04-01
                rate_type="REFERENCE_EOD",
                provider_id=prov_id,
                fetched_at=fetched,
            )
        ],
    )
    with pytest.raises(ProviderDataValidationError):
        await svc.sync_fx_rates(
            user_id=uid,
            adapter=bad_ts_fx,
            fx_pairs=[("USD", "INR")],
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 1),
        )

    async with factory() as s:
        assert (
            await s.execute(select(PriceHistory).where(PriceHistory.provider_id == prov_id))
        ).scalars().all() == []
        assert (
            await s.execute(
                select(CurrencyExchangeRate).where(CurrencyExchangeRate.provider_id == prov_id)
            )
        ).scalars().all() == []

    # 3. Delayed preflight (> stale_run_seconds) stays alive via heartbeat + consistent quote-level counts
    #    (2 instruments requested across 2 dates; inst1 returns 2 quotes, inst2 returns 0 -> requested=2, ingested=2, skipped=0)
    orig_resolve = InstrumentSymbolResolver.resolve_external_symbols

    async def _slow_resolve(self, **kwargs):
        await asyncio.sleep(0.22)
        return await orig_resolve(self, **kwargs)

    monkeypatch.setattr(InstrumentSymbolResolver, "resolve_external_symbols", _slow_resolve)

    multi_inst_adapter = _FakeAdapter(
        provider_code=prov_code,
        prices=[
            NormalizedPriceQuote(
                instrument_id=inst1_id,
                provider_id=prov_id,
                price_date=date(2025, 4, 1),
                price_timestamp=ts_apr,
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("510"),
                currency="INR",
                fetched_at=fetched,
            ),
            NormalizedPriceQuote(
                instrument_id=inst1_id,
                provider_id=prov_id,
                price_date=date(2025, 4, 2),
                price_timestamp=ts_apr + timedelta(days=1),
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("520"),
                currency="INR",
                fetched_at=fetched,
            ),
        ],
    )
    fast_fx = _FakeAdapter(
        provider_code=prov_code,
        fx=[
            NormalizedFxQuote(
                base_currency="USD",
                quote_currency="INR",
                rate=Decimal("84.50"),
                rate_date=date(2025, 4, 1),
                rate_timestamp=ts_apr,
                rate_type="REFERENCE_EOD",
                provider_id=prov_id,
                fetched_at=fetched,
            )
        ],
    )

    async def _concurrent_fx():
        await asyncio.sleep(0.14)  # runs after stale_run_seconds while slow_resolve is still in preflight
        return await svc.sync_fx_rates(
            user_id=uid,
            adapter=fast_fx,
            fx_pairs=[("USD", "INR")],
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 1),
        )

    res_p, res_fx = await asyncio.gather(
        svc.sync_prices(
            user_id=uid,
            adapter=multi_inst_adapter,
            instrument_ids=[inst1_id, inst2_id],
            preferred_id_types=("nse_symbol",),
            from_date=date(2025, 4, 1),
            to_date=date(2025, 4, 2),
        ),
        _concurrent_fx(),
    )
    assert res_p.status == "COMPLETED"
    assert res_p.requested_count == 2
    assert res_p.ingested_count == 2
    assert res_p.skipped_count == 0
    assert res_p.error_count == 0
    assert res_fx.status == "COMPLETED"

    # 4. Heartbeat DB failure is observable and fails closed
    monkeypatch.setattr(InstrumentSymbolResolver, "resolve_external_symbols", orig_resolve)

    async def _failing_hb(self, *, run_id, stop_event, hb_lost, hb_error):
        hb_error.append(RuntimeError("simulated heartbeat DB failure"))
        hb_lost.set()

    monkeypatch.setattr(MarketDataSyncService, "_heartbeat_loop", _failing_hb)
    with pytest.raises(ConflictError, match="Heartbeat lease lost"):
        await svc.sync_fx_rates(
            user_id=uid,
            adapter=fast_fx,
            fx_pairs=[("USD", "INR")],
            from_date=date(2025, 4, 2),
            to_date=date(2025, 4, 2),
        )


async def test_a23_rev3_mid_fetch_heartbeat_failure_interrupts_and_prevents_ingestion_pg(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rev 3: Heartbeat failure during delayed fetch cancels fetch immediately & prevents stale recovery/ingestion."""
    uid, prov_id, prov_code, inst1_id, _ = await _seed_a23_context(db_engine)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    keyring = KeyringSecretCipher({1: Fernet.generate_key().decode("utf-8")}, primary_version=1)
    svc = MarketDataSyncService(
        factory,
        keyring=keyring,
        stale_run_seconds=0.12,
        heartbeat_interval_seconds=0.04,
    )

    async with factory() as s:
        s.add(
            InstrumentIdentifier(
                instrument_id=inst1_id,
                id_type="nse_symbol",
                id_value=f"TCSR3_{inst1_id.hex[:6]}",
                effective_from=date(2020, 1, 1),
            )
        )
        await s.commit()

    ts = datetime(2025, 6, 1, 10, 0, tzinfo=timezone.utc)
    fetched = datetime(2025, 6, 1, 10, 5, tzinfo=timezone.utc)
    fetch_completed = False

    class _SlowAbortableAdapter(_FakeAdapter):
        async def fetch_prices(self, **kwargs):  # type: ignore[override]
            nonlocal fetch_completed
            await asyncio.sleep(0.40)  # would exceed stale_run_seconds if not cancelled
            fetch_completed = True
            return await super().fetch_prices(**kwargs)

    slow_adapter = _SlowAbortableAdapter(
        provider_code=prov_code,
        prices=[
            NormalizedPriceQuote(
                instrument_id=inst1_id,
                provider_id=prov_id,
                price_date=date(2025, 6, 1),
                price_timestamp=ts,
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("999"),
                currency="INR",
                fetched_at=fetched,
            )
        ],
    )
    fast_fx = _FakeAdapter(
        provider_code=prov_code,
        fx=[
            NormalizedFxQuote(
                base_currency="USD",
                quote_currency="INR",
                rate=Decimal("85.00"),
                rate_date=date(2025, 6, 1),
                rate_timestamp=ts,
                rate_type="REFERENCE_EOD",
                provider_id=prov_id,
                fetched_at=fetched,
            )
        ],
    )

    orig_hb = MarketDataSyncService._heartbeat_loop
    hb_calls = 0

    async def _fail_on_first_run_hb(self, *, run_id, stop_event, hb_lost, hb_error):
        nonlocal hb_calls
        hb_calls += 1
        if hb_calls == 1:
            await asyncio.sleep(0.04)
            hb_error.append(RuntimeError("mid-fetch DB outage"))
            hb_lost.set()
            return
        await orig_hb(
            self, run_id=run_id, stop_event=stop_event, hb_lost=hb_lost, hb_error=hb_error
        )

    monkeypatch.setattr(MarketDataSyncService, "_heartbeat_loop", _fail_on_first_run_hb)

    async def _run_aborted_price_sync():
        with pytest.raises(ConflictError, match="Heartbeat lease lost"):
            await svc.sync_prices(
                user_id=uid,
                adapter=slow_adapter,
                instrument_ids=[inst1_id],
                preferred_id_types=("nse_symbol",),
                from_date=date(2025, 6, 1),
                to_date=date(2025, 6, 1),
                idempotency_key="a23-r3-aborted",
            )

    async def _run_concurrent_fx_sync():
        await asyncio.sleep(0.15)  # past stale_run_seconds
        return await svc.sync_fx_rates(
            user_id=uid,
            adapter=fast_fx,
            fx_pairs=[("USD", "INR")],
            from_date=date(2025, 6, 1),
            to_date=date(2025, 6, 1),
            idempotency_key="a23-r3-fx",
        )

    _, fx_res = await asyncio.gather(_run_aborted_price_sync(), _run_concurrent_fx_sync())
    assert fetch_completed is False
    assert fx_res.status == "COMPLETED"

    async with factory() as s:
        aborted_run = (
            await s.execute(
                select(MarketDataSyncRun).where(
                    MarketDataSyncRun.provider_id == prov_id,
                    MarketDataSyncRun.idempotency_key == "a23-r3-aborted",
                )
            )
        ).scalar_one()
        assert aborted_run.status == "FAILED"
        assert aborted_run.failure_category == "HEARTBEAT_LEASE_LOST"

        # Zero quotes ingested from the aborted fetch
        assert (
            await s.execute(select(PriceHistory).where(PriceHistory.provider_id == prov_id))
        ).scalars().all() == []
