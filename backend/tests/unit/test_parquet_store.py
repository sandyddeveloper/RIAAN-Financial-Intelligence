"""Unit tests for Stage A7.1 Arrow schemas, Decimal precision, path safety, and immutable generations."""

from __future__ import annotations

import hashlib
import os
import tempfile
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from app.accounting.errors import InvalidFinancialValueError
from app.accounting.services.parquet_store import (
    FX_RATES_PARQUET_SCHEMA_V1,
    PRICES_PARQUET_SCHEMA_V1,
    ParquetFxRow,
    ParquetMarketDataStore,
    ParquetPriceRow,
)
from app.db.models.accounting import CurrencyExchangeRate, PriceHistory

pytestmark = pytest.mark.unit


def test_arrow_schemas_match_orm_decimal_precision_and_scale() -> None:
    price_cols = PriceHistory.__table__.columns
    for col_name in ("open_price", "high_price", "low_price", "close_price"):
        sa_type = price_cols[col_name].type
        arrow_field = PRICES_PARQUET_SCHEMA_V1.field(col_name)
        assert isinstance(arrow_field.type, pa.Decimal128Type)
        assert arrow_field.type.precision == sa_type.precision
        assert arrow_field.type.scale == sa_type.scale

    vol_sa = price_cols["volume"].type
    vol_arrow = PRICES_PARQUET_SCHEMA_V1.field("volume")
    assert isinstance(vol_arrow.type, pa.Decimal128Type)
    assert vol_arrow.type.precision == vol_sa.precision == 28
    assert vol_arrow.type.scale == vol_sa.scale == 6

    fx_cols = CurrencyExchangeRate.__table__.columns
    rate_sa = fx_cols["rate"].type
    rate_arrow = FX_RATES_PARQUET_SCHEMA_V1.field("rate")
    assert isinstance(rate_arrow.type, pa.Decimal128Type)
    assert rate_arrow.type.precision == rate_sa.precision == 20
    assert rate_arrow.type.scale == rate_sa.scale == 10


def test_parquet_price_and_fx_roundtrip_and_raw_adjusted_separation() -> None:
    inst_id = uuid4()
    prov_id = uuid4()
    quote_digest = hashlib.sha256(b"canonical-quote-1").hexdigest()
    now_utc = datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc)

    with tempfile.TemporaryDirectory() as tmp_dir:
        store = ParquetMarketDataStore(tmp_dir)
        p_rows = [
            ParquetPriceRow(
                instrument_id=inst_id,
                provider_id=prov_id,
                price_date=date(2025, 1, 16),
                price_timestamp=datetime(2025, 1, 16, 10, 0, 0, tzinfo=timezone.utc),
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                open_price=Decimal("1234.5678901234"),
                high_price=Decimal("1250.0000000000"),
                low_price=Decimal("1220.1234567890"),
                close_price=Decimal("1245.9876543210"),
                volume=Decimal("12345678.123456"),
                currency="INR",
                checksum_sha256=quote_digest,
                fetched_at=now_utc,
                row_id=2,
            ),
            ParquetPriceRow(
                instrument_id=inst_id,
                provider_id=prov_id,
                price_date=date(2025, 1, 15),
                price_timestamp=datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc),
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                open_price=None,
                high_price=None,
                low_price=None,
                close_price=Decimal("1230.0000000001"),
                volume=None,
                currency="INR",
                checksum_sha256=quote_digest,
                fetched_at=now_utc,
                row_id=1,
            ),
        ]
        art_raw = store.write_price_generation(
            instrument_id=inst_id,
            provider_id=prov_id,
            interval="1D",
            is_adjusted=False,
            partition_year=2025,
            rows=p_rows,
        )
        assert art_raw.relative_path.startswith(f"prices/raw/1D/{inst_id}/2025/gen_")
        assert art_raw.row_count == 2
        assert art_raw.min_date == date(2025, 1, 15)
        assert art_raw.max_date == date(2025, 1, 16)

        read_back = store.read_price_generation(
            relative_path=art_raw.relative_path,
            expected_sha256=art_raw.file_sha256,
        )
        # Deterministically sorted ascending by date/timestamp
        assert [r.price_date for r in read_back] == [date(2025, 1, 15), date(2025, 1, 16)]
        assert read_back[0].close_price == Decimal("1230.0000000001")
        assert read_back[1].close_price == Decimal("1245.9876543210")
        assert read_back[1].volume == Decimal("12345678.123456")
        assert read_back[1].checksum_sha256 == quote_digest

        # Adjusted generation lives in separate directory
        adj_rows = [
            ParquetPriceRow(
                instrument_id=inst_id,
                provider_id=prov_id,
                price_date=date(2025, 1, 15),
                price_timestamp=datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc),
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=True,
                open_price=None,
                high_price=None,
                low_price=None,
                close_price=Decimal("615.0000000000"),
                volume=None,
                currency="INR",
                checksum_sha256=quote_digest,
                fetched_at=now_utc,
            )
        ]
        art_adj = store.write_price_generation(
            instrument_id=inst_id,
            provider_id=prov_id,
            interval="1D",
            is_adjusted=True,
            partition_year=2025,
            rows=adj_rows,
        )
        assert art_adj.relative_path.startswith(f"prices/adjusted/1D/{inst_id}/2025/gen_")

        fx_art = store.write_fx_generation(
            base_currency="USD",
            quote_currency="INR",
            provider_id=prov_id,
            rate_type="REFERENCE_EOD",
            partition_year=2025,
            rows=[
                ParquetFxRow(
                    base_currency="USD",
                    quote_currency="INR",
                    rate_date=date(2025, 1, 15),
                    rate_timestamp=datetime(2025, 1, 15, 7, 30, 0, tzinfo=timezone.utc),
                    provider_id=prov_id,
                    rate_type="REFERENCE_EOD",
                    rate=Decimal("86.1234567890"),
                    fetched_at=now_utc,
                )
            ],
        )
        assert fx_art.relative_path.startswith("fx/USD_INR/REFERENCE_EOD/2025/gen_")
        fx_back = store.read_fx_generation(
            relative_path=fx_art.relative_path, expected_sha256=fx_art.file_sha256
        )
        assert fx_back[0].rate == Decimal("86.1234567890")


def test_parquet_checksum_mismatch_missing_file_and_orphan_cleanup() -> None:
    inst_id = uuid4()
    prov_id = uuid4()
    quote_digest = hashlib.sha256(b"q").hexdigest()
    now_utc = datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    row = ParquetPriceRow(
        instrument_id=inst_id,
        provider_id=prov_id,
        price_date=date(2025, 1, 15),
        price_timestamp=now_utc,
        interval="1D",
        price_type="EOD_CLOSE",
        is_adjusted=False,
        open_price=None,
        high_price=None,
        low_price=None,
        close_price=Decimal("100.0000000000"),
        volume=None,
        currency="INR",
        checksum_sha256=quote_digest,
        fetched_at=now_utc,
    )

    with tempfile.TemporaryDirectory() as tmp_dir:
        store = ParquetMarketDataStore(tmp_dir)
        art1 = store.write_price_generation(
            instrument_id=inst_id,
            provider_id=prov_id,
            interval="1D",
            is_adjusted=False,
            partition_year=2025,
            rows=[row],
        )
        art2 = store.write_price_generation(
            instrument_id=inst_id,
            provider_id=prov_id,
            interval="1D",
            is_adjusted=False,
            partition_year=2025,
            rows=[row],
        )
        assert art1.relative_path != art2.relative_path

        # Checksum mismatch fails closed
        with pytest.raises(InvalidFinancialValueError, match="checksum mismatch"):
            store.read_price_generation(
                relative_path=art2.relative_path, expected_sha256="0" * 64
            )

        # Missing file fails closed
        with pytest.raises(InvalidFinancialValueError, match="missing"):
            store.read_price_generation(
                relative_path="prices/raw/1D/missing/2025/gen_none.parquet",
                expected_sha256=art2.file_sha256,
            )

        # Orphan cleanup removes only unreferenced art1, preserving art2
        removed = store.cleanup_orphan_generations(
            referenced_relative_paths={art2.relative_path}
        )
        assert removed == 1
        assert not (Path(tmp_dir) / art1.relative_path).exists()
        assert (Path(tmp_dir) / art2.relative_path).exists()


def test_parquet_path_containment_and_failed_write_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inst_id = uuid4()
    prov_id = uuid4()
    quote_digest = hashlib.sha256(b"q").hexdigest()
    now_utc = datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    row = ParquetPriceRow(
        instrument_id=inst_id,
        provider_id=prov_id,
        price_date=date(2025, 1, 15),
        price_timestamp=now_utc,
        interval="1D",
        price_type="EOD_CLOSE",
        is_adjusted=False,
        open_price=None,
        high_price=None,
        low_price=None,
        close_price=Decimal("100.0000000000"),
        volume=None,
        currency="INR",
        checksum_sha256=quote_digest,
        fetched_at=now_utc,
    )

    with tempfile.TemporaryDirectory() as tmp_dir:
        store = ParquetMarketDataStore(tmp_dir, max_file_bytes=10)
        # Exceeding max_file_bytes cleans up .tmp and leaves no partial .parquet
        with pytest.raises(InvalidFinancialValueError, match="max_file_bytes"):
            store.write_price_generation(
                instrument_id=inst_id,
                provider_id=prov_id,
                interval="1D",
                is_adjusted=False,
                partition_year=2025,
                rows=[row],
            )
        assert list(Path(tmp_dir).rglob("*.parquet")) == []

        # Simulated write failure cleans up .tmp
        def _boom(*_args, **_kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(pq, "write_table", _boom)
        store_ok = ParquetMarketDataStore(tmp_dir)
        with pytest.raises(OSError, match="disk full"):
            store_ok.write_price_generation(
                instrument_id=inst_id,
                provider_id=prov_id,
                interval="1D",
                is_adjusted=False,
                partition_year=2025,
                rows=[row],
            )
        assert list(Path(tmp_dir).rglob("*.parquet")) == []

        # Path traversal / absolute / backslash / NUL rejection
        for bad_path in (
            "../escape.parquet",
            "/abs/path.parquet",
            "prices\\raw\\a.parquet",
            "prices/raw\x00/a.parquet",
            "C:/prices/a.parquet",
        ):
            with pytest.raises(InvalidFinancialValueError):
                store_ok._resolve_safe_relative_path(bad_path)

        # Symlink escape rejection (best effort where OS permits symlink creation)
        sym_path = Path(tmp_dir) / "sym_link"
        try:
            os.symlink(tmp_dir, sym_path)
        except OSError:
            pass
        else:
            with pytest.raises(InvalidFinancialValueError, match="Symlink"):
                store_ok._resolve_safe_relative_path("sym_link/file.parquet")


def test_parquet_exact_decimal_rejection_stale_tmp_cleanup_and_tie_breakers() -> None:
    import time

    inst_id = uuid4()
    prov_id = uuid4()
    quote_digest = hashlib.sha256(b"q").hexdigest()
    now_utc = datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc)

    def _p(
        close_px: Decimal,
        vol: Decimal | None = None,
    ) -> ParquetPriceRow:
        return ParquetPriceRow(
            instrument_id=inst_id,
            provider_id=prov_id,
            price_date=date(2025, 1, 15),
            price_timestamp=now_utc,
            interval="1D",
            price_type="EOD_CLOSE",
            is_adjusted=False,
            open_price=None,
            high_price=None,
            low_price=None,
            close_price=close_px,
            volume=vol,
            currency="INR",
            checksum_sha256=quote_digest,
            fetched_at=now_utc,
        )

    with tempfile.TemporaryDirectory() as tmp_dir:
        store = ParquetMarketDataStore(tmp_dir)

        # Excess fractional digits, precision overflow, and non-finite Decimals must be rejected
        for bad_px in (
            Decimal("100.12345678901"),
            Decimal("123456789012345.0"),
            Decimal("NaN"),
            Decimal("Infinity"),
        ):
            with pytest.raises(InvalidFinancialValueError):
                store.write_price_generation(
                    instrument_id=inst_id,
                    provider_id=prov_id,
                    interval="1D",
                    is_adjusted=False,
                    partition_year=2025,
                    rows=[_p(bad_px)],
                )

        with pytest.raises(InvalidFinancialValueError, match="scale"):
            store.write_price_generation(
                instrument_id=inst_id,
                provider_id=prov_id,
                interval="1D",
                is_adjusted=False,
                partition_year=2025,
                rows=[_p(Decimal("100"), vol=Decimal("1.1234567"))],
            )

        with pytest.raises(InvalidFinancialValueError, match="scale"):
            store.write_fx_generation(
                base_currency="USD",
                quote_currency="INR",
                provider_id=prov_id,
                rate_type="REFERENCE_EOD",
                partition_year=2025,
                rows=[
                    ParquetFxRow(
                        base_currency="USD",
                        quote_currency="INR",
                        rate_date=date(2025, 1, 15),
                        rate_timestamp=now_utc,
                        provider_id=prov_id,
                        rate_type="REFERENCE_EOD",
                        rate=Decimal("85.12345678901"),
                        fetched_at=now_utc,
                    )
                ],
            )

        # Deterministic tie-breaker when timestamps and default row_id=0 match
        r_low = _p(Decimal("100.00"))
        r_high = _p(Decimal("200.00"))
        art_fwd = store.write_price_generation(
            instrument_id=inst_id,
            provider_id=prov_id,
            interval="1D",
            is_adjusted=False,
            partition_year=2025,
            rows=[r_low, r_high],
        )
        art_rev = store.write_price_generation(
            instrument_id=inst_id,
            provider_id=prov_id,
            interval="1D",
            is_adjusted=False,
            partition_year=2025,
            rows=[r_high, r_low],
        )
        assert art_fwd.file_sha256 == art_rev.file_sha256
        read_fwd = store.read_price_generation(
            relative_path=art_fwd.relative_path, expected_sha256=art_fwd.file_sha256
        )
        assert [r.close_price for r in read_fwd] == [Decimal("100.00"), Decimal("200.00")]

        # Stale .tmp_ crash leftover is reclaimed; active .tmp_ is preserved
        tmp_old = Path(tmp_dir) / "prices" / ".tmp_crash.parquet"
        tmp_new = Path(tmp_dir) / "prices" / ".tmp_active.parquet"
        tmp_old.parent.mkdir(parents=True, exist_ok=True)
        tmp_old.write_bytes(b"partial")
        tmp_new.write_bytes(b"active")
        old_time = time.time() - 7200
        os.utime(tmp_old, (old_time, old_time))

        removed = store.cleanup_orphan_generations(
            referenced_relative_paths={art_fwd.relative_path, art_rev.relative_path},
            stale_tmp_max_age_seconds=3600,
        )
        assert removed == 1
        assert not tmp_old.exists()
        assert tmp_new.exists()

        # Null-vs-zero tie-breaker: None and Decimal("0") must sort deterministically
        r_vol_none = _p(Decimal("100.00"), vol=None)
        r_vol_zero = _p(Decimal("100.00"), vol=Decimal("0"))
        art_nz = store.write_price_generation(
            instrument_id=inst_id,
            provider_id=prov_id,
            interval="1D",
            is_adjusted=False,
            partition_year=2025,
            rows=[r_vol_none, r_vol_zero],
        )
        art_zn = store.write_price_generation(
            instrument_id=inst_id,
            provider_id=prov_id,
            interval="1D",
            is_adjusted=False,
            partition_year=2025,
            rows=[r_vol_zero, r_vol_none],
        )
        assert art_nz.file_sha256 == art_zn.file_sha256
        read_nz = store.read_price_generation(
            relative_path=art_nz.relative_path, expected_sha256=art_nz.file_sha256
        )
        assert [r.volume for r in read_nz] == [None, Decimal("0.000000")]

        # Active writer holding sidecar lock protects old .tmp_ from cleanup
        from app.accounting.services.parquet_store import _active_tmp_writer_lock

        tmp_slow = Path(tmp_dir) / "prices" / ".tmp_slow_active.parquet"
        coord_lock = Path(tmp_dir) / ".parquet_gc_coord.lock"
        tmp_slow.write_bytes(b"in-progress")
        os.utime(tmp_slow, (old_time, old_time))

        with _active_tmp_writer_lock(tmp_slow, coord_lock_path=coord_lock):
            removed_while_locked = store.cleanup_orphan_generations(
                referenced_relative_paths={
                    art_fwd.relative_path,
                    art_rev.relative_path,
                    art_nz.relative_path,
                    art_zn.relative_path,
                },
                stale_tmp_max_age_seconds=3600,
            )
            assert removed_while_locked == 0
            assert tmp_slow.exists()

        # Once writer lock is released, stale .tmp_ is safely reclaimed
        removed_after_release = store.cleanup_orphan_generations(
            referenced_relative_paths={
                art_fwd.relative_path,
                art_rev.relative_path,
                art_nz.relative_path,
                art_zn.relative_path,
            },
            stale_tmp_max_age_seconds=3600,
        )
        assert removed_after_release == 1
        assert not tmp_slow.exists()


def _mp_hold_tmp_lock(
    tmp_path_str: str, coord_lock_str: str, ready_evt: object, release_evt: object
) -> None:
    from app.accounting.services.parquet_store import _active_tmp_writer_lock

    with _active_tmp_writer_lock(
        Path(tmp_path_str), coord_lock_path=Path(coord_lock_str)
    ):
        ready_evt.set()  # type: ignore[attr-defined]
        release_evt.wait(timeout=10.0)  # type: ignore[attr-defined]


def _mp_cleanup_race_worker(root_dir: str, iterations: int) -> None:
    store = ParquetMarketDataStore(root_dir)
    for _ in range(iterations):
        store.cleanup_orphan_generations(
            referenced_relative_paths=set(), stale_tmp_max_age_seconds=0
        )


def test_parquet_multiprocess_lock_and_cleanup_race() -> None:
    import multiprocessing
    import time

    from app.accounting.services.parquet_store import (
        _acquire_nonblocking_lock,
        _release_lock_fd,
    )

    with tempfile.TemporaryDirectory() as tmp_dir:
        store = ParquetMarketDataStore(tmp_dir)
        tmp_file = Path(tmp_dir) / "prices" / ".tmp_mp_active.parquet"
        tmp_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_file.write_bytes(b"mp-in-progress")
        old_time = time.time() - 7200
        os.utime(tmp_file, (old_time, old_time))

        ctx = multiprocessing.get_context("spawn")
        coord_lock = Path(tmp_dir) / ".parquet_gc_coord.lock"
        ready_evt = ctx.Event()
        release_evt = ctx.Event()
        proc = ctx.Process(
            target=_mp_hold_tmp_lock,
            args=(str(tmp_file), str(coord_lock), ready_evt, release_evt),
            daemon=True,
        )
        proc.start()
        try:
            assert ready_evt.wait(timeout=10.0)
            # Another process cannot acquire the lock or delete the active .tmp_
            assert _acquire_nonblocking_lock(tmp_file.with_suffix(".lock")) is None
            assert (
                store.cleanup_orphan_generations(
                    referenced_relative_paths=set(), stale_tmp_max_age_seconds=3600
                )
                == 0
            )
            assert tmp_file.exists()

            release_evt.set()
            proc.join(timeout=10.0)
            assert proc.exitcode == 0
        finally:
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=2.0)

        # After child exits, lock is released without unlink race and cleanup reclaims .tmp_
        fd = _acquire_nonblocking_lock(tmp_file.with_suffix(".lock"))
        assert fd is not None
        _release_lock_fd(fd)

        assert (
            store.cleanup_orphan_generations(
                referenced_relative_paths=set(), stale_tmp_max_age_seconds=3600
            )
            == 1
        )
        assert not tmp_file.exists()

        # Lock-acquired / before-.parquet-created window: aged .lock held by writer
        # must NOT be unlinked by cleanup before the writer creates .parquet or exits.
        pre_tmp = Path(tmp_dir) / "prices" / ".tmp_pre_create.parquet"
        pre_lock = pre_tmp.with_suffix(".lock")
        ready_evt2 = ctx.Event()
        release_evt2 = ctx.Event()
        proc2 = ctx.Process(
            target=_mp_hold_tmp_lock,
            args=(str(pre_tmp), str(coord_lock), ready_evt2, release_evt2),
            daemon=True,
        )
        proc2.start()
        try:
            assert ready_evt2.wait(timeout=10.0)
            assert pre_lock.exists()
            assert not pre_tmp.exists()
            os.utime(pre_lock, (old_time, old_time))

            store.cleanup_orphan_generations(
                referenced_relative_paths=set(), stale_tmp_max_age_seconds=3600
            )
            assert pre_lock.exists()

            release_evt2.set()
            proc2.join(timeout=10.0)
            assert proc2.exitcode == 0
        finally:
            if proc2.is_alive():
                proc2.kill()
                proc2.join(timeout=2.0)

        os.utime(pre_lock, (old_time, old_time))
        store.cleanup_orphan_generations(
            referenced_relative_paths=set(), stale_tmp_max_age_seconds=3600
        )
        assert not pre_lock.exists()

        # Concurrent cleanup + lock reacquisition across two processes under coord lock
        from app.accounting.services.parquet_store import (
            _active_tmp_writer_lock,
            _blocking_coord_lock,
        )

        race_tmp = Path(tmp_dir) / "prices" / ".tmp_race_reacquire.parquet"
        race_proc = ctx.Process(
            target=_mp_cleanup_race_worker,
            args=(tmp_dir, 25),
            daemon=True,
        )
        race_proc.start()
        try:
            for _ in range(25):
                with _active_tmp_writer_lock(race_tmp, coord_lock_path=coord_lock):
                    assert race_tmp.with_suffix(".lock").exists()
            race_proc.join(timeout=15.0)
            assert race_proc.exitcode == 0
        finally:
            if race_proc.is_alive():
                race_proc.kill()
                race_proc.join(timeout=2.0)

        store.cleanup_orphan_generations(
            referenced_relative_paths=set(), stale_tmp_max_age_seconds=0
        )
        assert not race_tmp.with_suffix(".lock").exists()
        assert coord_lock.exists()

        # Symlink at coordination lock path must be rejected
        sym_coord = Path(tmp_dir) / ".sym_coord.lock"
        try:
            os.symlink(coord_lock, sym_coord)
        except OSError:
            pass
        else:
            with pytest.raises(InvalidFinancialValueError, match="symlink"):
                with _blocking_coord_lock(sym_coord):
                    pass
