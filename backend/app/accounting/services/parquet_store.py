"""Immutable-generation Apache Parquet market-data archive store (Phase A7.1).

Design invariants:
- PostgreSQL ``PriceHistory`` and ``CurrencyExchangeRate`` remain authoritative for
  transactional market data and valuation.
- Parquet partitions use **immutable generation files** (``gen_<uuid>.parquet``) so
  a crash or concurrent reader never observes a partially overwritten file.
- ``raw`` (``is_adjusted=False``) and ``adjusted`` (``is_adjusted=True``) price series
  are strictly separated; FX partitions use ``rate_type`` with ``is_adjusted=False``.
- Arrow v1 schemas match PostgreSQL ``NUMERIC`` precision/scale exactly:
  prices ``decimal128(24, 10)``, volume ``decimal128(28, 6)``, FX ``decimal128(20, 10)``.
  Values exceeding precision or fractional scale are rejected rather than rounded.
- ``PriceHistory.checksum_sha256`` (canonical quote digest) is preserved unchanged inside
  Parquet data, separate from ``MarketDataParquetCatalog.file_sha256`` (file digest).
- Durability: temporary files are flushed and ``os.fsync``ed before rename, and on POSIX
  the containing directory is ``os.fsync``ed after ``os.replace`` (Windows does not support
  directory ``fsync`` via ``os.open``).
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Iterator, Literal
from uuid import UUID, uuid4

import pyarrow as pa
import pyarrow.parquet as pq
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.errors import (
    InvalidFinancialValueError,
    ParquetChecksumMismatchError,
    ParquetMissingFileError,
    ParquetSchemaMismatchError,
)
from app.core.exceptions import ConflictError
from app.db.models.accounting.market_data_providers import MarketDataParquetCatalog

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_VALID_PRICE_INTERVALS = frozenset({"1D", "1H", "SPOT", "NAV"})
_VALID_FX_RATE_TYPES = frozenset({"REFERENCE_EOD", "SPOT", "MANUAL", "INVERSE_DERIVED"})
_VALID_COMPRESSIONS = frozenset({"zstd", "snappy", "none"})

PRICES_PARQUET_SCHEMA_V1: pa.Schema = pa.schema(
    [
        pa.field("instrument_id", pa.string(), nullable=False),
        pa.field("provider_id", pa.string(), nullable=False),
        pa.field("price_date", pa.date32(), nullable=False),
        pa.field("price_timestamp", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("interval", pa.string(), nullable=False),
        pa.field("price_type", pa.string(), nullable=False),
        pa.field("is_adjusted", pa.bool_(), nullable=False),
        pa.field("open_price", pa.decimal128(24, 10), nullable=True),
        pa.field("high_price", pa.decimal128(24, 10), nullable=True),
        pa.field("low_price", pa.decimal128(24, 10), nullable=True),
        pa.field("close_price", pa.decimal128(24, 10), nullable=False),
        pa.field("volume", pa.decimal128(28, 6), nullable=True),
        pa.field("currency", pa.string(), nullable=False),
        pa.field("checksum_sha256", pa.string(), nullable=False),
        pa.field("fetched_at", pa.timestamp("us", tz="UTC"), nullable=False),
    ]
)

FX_RATES_PARQUET_SCHEMA_V1: pa.Schema = pa.schema(
    [
        pa.field("base_currency", pa.string(), nullable=False),
        pa.field("quote_currency", pa.string(), nullable=False),
        pa.field("rate_date", pa.date32(), nullable=False),
        pa.field("rate_timestamp", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("provider_id", pa.string(), nullable=False),
        pa.field("rate_type", pa.string(), nullable=False),
        pa.field("rate", pa.decimal128(20, 10), nullable=False),
        pa.field("fetched_at", pa.timestamp("us", tz="UTC"), nullable=False),
    ]
)


@dataclass(frozen=True)
class ParquetPriceRow:
    """Canonical price row for Parquet archive export and verified read-back."""

    instrument_id: UUID
    provider_id: UUID
    price_date: date
    price_timestamp: datetime
    interval: str
    price_type: str
    is_adjusted: bool
    open_price: Decimal | None
    high_price: Decimal | None
    low_price: Decimal | None
    close_price: Decimal
    volume: Decimal | None
    currency: str
    checksum_sha256: str
    fetched_at: datetime
    row_id: int = 0


@dataclass(frozen=True)
class ParquetFxRow:
    """Canonical FX rate row for Parquet archive export and verified read-back."""

    base_currency: str
    quote_currency: str
    rate_date: date
    rate_timestamp: datetime
    provider_id: UUID
    rate_type: str
    rate: Decimal
    fetched_at: datetime
    row_id: int = 0


@dataclass(frozen=True)
class WrittenGenerationArtifact:
    """Metadata of a validated, immutable Parquet generation file on disk."""

    dataset_kind: Literal["PRICES", "FX_RATES"]
    generation_id: UUID
    relative_path: str
    file_sha256: str
    file_size_bytes: int
    row_count: int
    min_date: date
    max_date: date
    min_timestamp: datetime
    max_timestamp: datetime
    schema_version: str = "v1"


def _ensure_utc(dt: datetime, *, field_name: str) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise InvalidFinancialValueError(f"{field_name} must be timezone-aware.")
    return dt.astimezone(timezone.utc)


def _validate_exact_decimal(
    val: Decimal | None, *, precision: int, scale: int, field_name: str
) -> Decimal | None:
    """Validate that ``val`` fits ``NUMERIC(precision, scale)`` without silent rounding."""
    if val is None:
        return None
    if not val.is_finite():
        raise InvalidFinancialValueError(
            f"Non-finite Decimal for {field_name} cannot be written to Parquet."
        )
    quant = Decimal(10) ** -scale
    quantized = val.quantize(quant)
    if quantized != val:
        raise InvalidFinancialValueError(
            f"Decimal value for {field_name} exceeds allowed scale ({scale}) and would lose precision."
        )
    if len(quantized.as_tuple().digits) > precision:
        raise InvalidFinancialValueError(
            f"Decimal value for {field_name} exceeds allowed precision ({precision}, {scale})."
        )
    return quantized


def _fsync_directory(dir_path: Path) -> None:
    """Best-effort directory fsync on POSIX; no-op on platforms without dir fd fsync."""
    if os.name != "posix":
        return
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    dir_fd = os.open(dir_path, flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _acquire_nonblocking_lock(lock_path: Path) -> int | None:
    """Try to acquire an OS-level non-blocking exclusive lock on ``lock_path``.

    Verifies inode stability on POSIX so an unlinked file descriptor is never
    treated as a valid lock. Kernel automatically releases the lock on crash/exit.
    """
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "posix":
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Ensure the locked fd still corresponds to the current directory entry.
            try:
                path_ino = os.stat(lock_path).st_ino
                fd_ino = os.fstat(fd).st_ino
            except OSError:
                os.close(fd)
                return None
            if path_ino != fd_ino:
                os.close(fd)
                return None
        elif os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        os.close(fd)
        return None
    return fd


def _release_lock_fd(fd: int) -> None:
    """Unlock and close ``fd`` without unlinking the lock file (preventing inode races)."""
    try:
        if os.name == "posix":
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
        elif os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


@contextmanager
def _blocking_coord_lock(coord_lock_path: Path) -> Iterator[None]:
    """Acquire a stable, never-unlinked coordination lock for sidecar lock lifecycle."""
    if coord_lock_path.is_symlink():
        raise InvalidFinancialValueError(
            "Coordination lock path cannot be a symlink."
        )
    coord_lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(coord_lock_path, flags, 0o600)
    except OSError as exc:
        raise InvalidFinancialValueError(
            f"Cannot safely open coordination lock {coord_lock_path.name}."
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise InvalidFinancialValueError(
                "Coordination lock path is not a regular file."
            )
        if os.name == "posix":
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        elif os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        yield
    finally:
        _release_lock_fd(fd)


@contextmanager
def _active_tmp_writer_lock(tmp_path: Path, *, coord_lock_path: Path) -> Iterator[None]:
    """Hold an OS-level exclusive lock on ``tmp_path``'s sidecar ``.lock`` during write."""
    lock_path = tmp_path.with_suffix(".lock")
    with _blocking_coord_lock(coord_lock_path):
        fd = _acquire_nonblocking_lock(lock_path)
    if fd is None:
        raise ConflictError(f"Temporary generation lock is already held: {lock_path.name}")
    try:
        yield
    finally:
        _release_lock_fd(fd)


def _open_regular_readonly(path: Path) -> int:
    """Open ``path`` read-only with ``O_NOFOLLOW`` and verify it is a regular file."""
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        raise ParquetMissingFileError(
            f"Parquet generation file is missing: {path.name}"
        ) from exc
    except OSError as exc:
        raise InvalidFinancialValueError(
            f"Cannot safely open Parquet file {path.name}."
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise InvalidFinancialValueError(
                f"Parquet path is not a regular file: {path.name}"
            )
    except Exception:
        os.close(fd)
        raise
    return fd


def _compute_file_sha256(path: Path) -> tuple[str, int]:
    """Compute SHA-256 and byte length over an opened regular file."""
    fd = _open_regular_readonly(path)
    try:
        hasher = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            hasher.update(chunk)
            total += len(chunk)
        return hasher.hexdigest(), total
    finally:
        os.close(fd)


class ParquetMarketDataStore:
    """Safe, immutable-generation Parquet archive storage under ``parquet_dir``."""

    def __init__(
        self,
        root_dir: str | Path,
        *,
        compression: Literal["zstd", "snappy", "none"] = "zstd",
        max_export_rows: int = 250_000,
        max_file_bytes: int = 100 * 1024 * 1024,
    ) -> None:
        if compression not in _VALID_COMPRESSIONS:
            raise InvalidFinancialValueError(f"Unsupported Parquet compression {compression!r}.")
        self._root_raw = Path(root_dir)
        self._compression = None if compression == "none" else compression
        self._max_export_rows = max_export_rows
        self._max_file_bytes = max_file_bytes

    def ensure_parquet_dir_ready(self) -> Path:
        """Create and verify that ``parquet_dir`` is a writable non-symlink directory."""
        if self._root_raw.exists() and self._root_raw.is_symlink():
            raise InvalidFinancialValueError("Configured parquet_dir cannot be a symlink.")
        self._root_raw.mkdir(parents=True, exist_ok=True)
        resolved = self._root_raw.resolve()
        if not resolved.is_dir():
            raise InvalidFinancialValueError("Configured parquet_dir is not a directory.")
        probe = resolved / f".write_probe_{uuid4().hex}.tmp"
        try:
            probe.write_bytes(b"ok")
        except OSError as exc:
            raise InvalidFinancialValueError(
                "Configured parquet_dir is not writable by the backend runtime."
            ) from exc
        finally:
            try:
                probe.unlink(missing_ok=True)
            except OSError:
                pass
        return resolved

    def _resolve_safe_relative_path(self, relative_path: str) -> Path:
        """Validate and resolve a relative POSIX path strictly inside ``parquet_dir``."""
        if not relative_path or "\x00" in relative_path:
            raise InvalidFinancialValueError("Invalid Parquet relative_path.")
        if "\\" in relative_path or relative_path.startswith("/") or ":" in relative_path:
            raise InvalidFinancialValueError("Parquet relative_path must be a relative POSIX path.")
        parts = relative_path.split("/")
        if any(p in {"", ".", ".."} for p in parts):
            raise InvalidFinancialValueError("Parquet relative_path contains forbidden segment.")

        root = self._root_raw.resolve()
        cur = root
        for part in parts:
            cur = cur / part
            if cur.exists() and cur.is_symlink():
                raise InvalidFinancialValueError(
                    "Symlink detected inside Parquet storage path; read/write aborted."
                )
        resolved = cur.resolve()
        if not resolved.is_relative_to(root):
            raise InvalidFinancialValueError("Parquet path escapes configured parquet_dir.")
        return resolved

    def _write_table_generation(
        self,
        *,
        dataset_kind: Literal["PRICES", "FX_RATES"],
        partition_rel_dir: str,
        table: pa.Table,
        expected_schema: pa.Schema,
        min_date: date,
        max_date: date,
        min_ts: datetime,
        max_ts: datetime,
    ) -> WrittenGenerationArtifact:
        root = self.ensure_parquet_dir_ready()
        gen_id = uuid4()
        rel_path = f"{partition_rel_dir}/gen_{gen_id.hex}.parquet"
        dest_path = self._resolve_safe_relative_path(rel_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)

        if dest_path.exists():
            raise ConflictError(f"Immutable generation path already exists: {rel_path}")

        tmp_path = dest_path.parent / f".tmp_{uuid4().hex}.parquet"
        coord_lock_path = self._resolve_safe_relative_path(".parquet_gc_coord.lock")
        with _active_tmp_writer_lock(tmp_path, coord_lock_path=coord_lock_path):
            try:
                with open(tmp_path, "wb") as tmp_f:
                    pq.write_table(
                        table,
                        tmp_f,
                        compression=self._compression,
                        use_dictionary=True,
                        write_statistics=True,
                    )
                    tmp_f.flush()
                    os.fsync(tmp_f.fileno())
                file_sha256, file_size = _compute_file_sha256(tmp_path)
                if file_size > self._max_file_bytes:
                    raise InvalidFinancialValueError(
                        f"Parquet generation exceeds max_file_bytes ({self._max_file_bytes})."
                    )
                verified_table = pq.read_table(tmp_path)
                if not verified_table.schema.equals(expected_schema, check_metadata=False):
                    raise InvalidFinancialValueError(
                        "Written Parquet schema verification failed."
                    )
                if verified_table.num_rows != table.num_rows:
                    raise InvalidFinancialValueError(
                        "Written Parquet row_count verification failed."
                    )

                # Re-check containment immediately before atomic rename into immutable path.
                if not tmp_path.resolve().is_relative_to(root):
                    raise InvalidFinancialValueError("Temporary Parquet path escaped root.")
                os.replace(tmp_path, dest_path)
                _fsync_directory(dest_path.parent)
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

        return WrittenGenerationArtifact(
            dataset_kind=dataset_kind,
            generation_id=gen_id,
            relative_path=rel_path,
            file_sha256=file_sha256,
            file_size_bytes=file_size,
            row_count=table.num_rows,
            min_date=min_date,
            max_date=max_date,
            min_timestamp=min_ts,
            max_timestamp=max_ts,
        )

    def write_price_generation(
        self,
        *,
        instrument_id: UUID,
        provider_id: UUID,
        interval: str,
        is_adjusted: bool,
        partition_year: int,
        rows: list[ParquetPriceRow],
    ) -> WrittenGenerationArtifact:
        """Write an immutable, deterministically sorted PRICE Parquet generation."""
        if interval not in _VALID_PRICE_INTERVALS:
            raise InvalidFinancialValueError(f"Unsupported price interval {interval!r}.")
        if not rows:
            raise InvalidFinancialValueError("Cannot write an empty Parquet price partition.")
        if len(rows) > self._max_export_rows:
            raise InvalidFinancialValueError(
                f"Price export exceeds max_export_rows ({self._max_export_rows})."
            )

        _zero = Decimal("0")
        sorted_rows = sorted(
            rows,
            key=lambda r: (
                r.price_date,
                _ensure_utc(r.price_timestamp, field_name="price_timestamp"),
                str(r.provider_id),
                r.row_id,
                r.interval,
                r.price_type,
                r.is_adjusted,
                r.close_price,
                (r.open_price is not None, r.open_price if r.open_price is not None else _zero),
                (r.high_price is not None, r.high_price if r.high_price is not None else _zero),
                (r.low_price is not None, r.low_price if r.low_price is not None else _zero),
                (r.volume is not None, r.volume if r.volume is not None else _zero),
                r.currency.upper(),
                r.checksum_sha256,
                _ensure_utc(r.fetched_at, field_name="fetched_at"),
            ),
        )
        for r in sorted_rows:
            if r.instrument_id != instrument_id or r.provider_id != provider_id:
                raise InvalidFinancialValueError("Price row identity mismatch for partition.")
            if r.interval != interval or r.is_adjusted != is_adjusted:
                raise InvalidFinancialValueError("Price row interval/adjustment mismatch.")
            if r.price_date.year != partition_year:
                raise InvalidFinancialValueError("Price row date outside partition_year.")
            if not _SHA256_RE.match(r.checksum_sha256):
                raise InvalidFinancialValueError("Invalid canonical quote checksum_sha256.")

        pydict = {
            "instrument_id": [str(r.instrument_id) for r in sorted_rows],
            "provider_id": [str(r.provider_id) for r in sorted_rows],
            "price_date": [r.price_date for r in sorted_rows],
            "price_timestamp": [
                _ensure_utc(r.price_timestamp, field_name="price_timestamp")
                for r in sorted_rows
            ],
            "interval": [r.interval for r in sorted_rows],
            "price_type": [r.price_type for r in sorted_rows],
            "is_adjusted": [bool(r.is_adjusted) for r in sorted_rows],
            "open_price": [
                _validate_exact_decimal(
                    r.open_price, precision=24, scale=10, field_name="open_price"
                )
                for r in sorted_rows
            ],
            "high_price": [
                _validate_exact_decimal(
                    r.high_price, precision=24, scale=10, field_name="high_price"
                )
                for r in sorted_rows
            ],
            "low_price": [
                _validate_exact_decimal(
                    r.low_price, precision=24, scale=10, field_name="low_price"
                )
                for r in sorted_rows
            ],
            "close_price": [
                _validate_exact_decimal(
                    r.close_price, precision=24, scale=10, field_name="close_price"
                )
                for r in sorted_rows
            ],
            "volume": [
                _validate_exact_decimal(
                    r.volume, precision=28, scale=6, field_name="volume"
                )
                for r in sorted_rows
            ],
            "currency": [r.currency.upper() for r in sorted_rows],
            "checksum_sha256": [r.checksum_sha256 for r in sorted_rows],
            "fetched_at": [
                _ensure_utc(r.fetched_at, field_name="fetched_at") for r in sorted_rows
            ],
        }
        table = pa.Table.from_pydict(pydict, schema=PRICES_PARQUET_SCHEMA_V1)
        adj_seg = "adjusted" if is_adjusted else "raw"
        rel_dir = f"prices/{adj_seg}/{interval}/{instrument_id}/{partition_year}"
        timestamps = pydict["price_timestamp"]
        return self._write_table_generation(
            dataset_kind="PRICES",
            partition_rel_dir=rel_dir,
            table=table,
            expected_schema=PRICES_PARQUET_SCHEMA_V1,
            min_date=sorted_rows[0].price_date,
            max_date=sorted_rows[-1].price_date,
            min_ts=min(timestamps),
            max_ts=max(timestamps),
        )

    def write_fx_generation(
        self,
        *,
        base_currency: str,
        quote_currency: str,
        provider_id: UUID,
        rate_type: str,
        partition_year: int,
        rows: list[ParquetFxRow],
    ) -> WrittenGenerationArtifact:
        """Write an immutable, deterministically sorted FX_RATES Parquet generation."""
        if rate_type not in _VALID_FX_RATE_TYPES:
            raise InvalidFinancialValueError(f"Unsupported FX rate_type {rate_type!r}.")
        if not rows:
            raise InvalidFinancialValueError("Cannot write an empty Parquet FX partition.")
        if len(rows) > self._max_export_rows:
            raise InvalidFinancialValueError(
                f"FX export exceeds max_export_rows ({self._max_export_rows})."
            )

        base_u, quote_u = base_currency.upper(), quote_currency.upper()
        sorted_rows = sorted(
            rows,
            key=lambda r: (
                r.rate_date,
                _ensure_utc(r.rate_timestamp, field_name="rate_timestamp"),
                str(r.provider_id),
                r.row_id,
                r.base_currency.upper(),
                r.quote_currency.upper(),
                r.rate_type,
                r.rate,
                _ensure_utc(r.fetched_at, field_name="fetched_at"),
            ),
        )
        for r in sorted_rows:
            if (
                r.base_currency.upper() != base_u
                or r.quote_currency.upper() != quote_u
                or r.provider_id != provider_id
                or r.rate_type != rate_type
            ):
                raise InvalidFinancialValueError("FX row identity mismatch for partition.")
            if r.rate_date.year != partition_year:
                raise InvalidFinancialValueError("FX row date outside partition_year.")

        pydict = {
            "base_currency": [r.base_currency.upper() for r in sorted_rows],
            "quote_currency": [r.quote_currency.upper() for r in sorted_rows],
            "rate_date": [r.rate_date for r in sorted_rows],
            "rate_timestamp": [
                _ensure_utc(r.rate_timestamp, field_name="rate_timestamp")
                for r in sorted_rows
            ],
            "provider_id": [str(r.provider_id) for r in sorted_rows],
            "rate_type": [r.rate_type for r in sorted_rows],
            "rate": [
                _validate_exact_decimal(r.rate, precision=20, scale=10, field_name="rate")
                for r in sorted_rows
            ],
            "fetched_at": [
                _ensure_utc(r.fetched_at, field_name="fetched_at") for r in sorted_rows
            ],
        }
        table = pa.Table.from_pydict(pydict, schema=FX_RATES_PARQUET_SCHEMA_V1)
        rel_dir = f"fx/{base_u}_{quote_u}/{rate_type}/{partition_year}"
        timestamps = pydict["rate_timestamp"]
        return self._write_table_generation(
            dataset_kind="FX_RATES",
            partition_rel_dir=rel_dir,
            table=table,
            expected_schema=FX_RATES_PARQUET_SCHEMA_V1,
            min_date=sorted_rows[0].rate_date,
            max_date=sorted_rows[-1].rate_date,
            min_ts=min(timestamps),
            max_ts=max(timestamps),
        )

    def _open_verified_table(
        self,
        *,
        relative_path: str,
        expected_sha256: str,
        expected_schema: pa.Schema,
    ) -> pa.Table:
        """Open, hash, and parse the exact same file descriptor (eliminating TOCTOU)."""
        path = self._resolve_safe_relative_path(relative_path)
        fd = _open_regular_readonly(path)
        with os.fdopen(fd, "rb") as f:
            hasher = hashlib.sha256()
            total = 0
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > self._max_file_bytes:
                    raise InvalidFinancialValueError(
                        f"Parquet file exceeds max_file_bytes: {relative_path}."
                    )
                hasher.update(chunk)
            if hasher.hexdigest() != expected_sha256:
                raise ParquetChecksumMismatchError(
                    f"Parquet checksum mismatch for {relative_path}."
                )
            f.seek(0)
            try:
                table = pq.read_table(f)
            except (pa.ArrowException, OSError, ValueError) as exc:
                raise InvalidFinancialValueError(
                    f"Malformed Parquet content for {relative_path}."
                ) from exc
        if not table.schema.equals(expected_schema, check_metadata=False):
            raise ParquetSchemaMismatchError(
                f"Parquet schema mismatch for {relative_path}."
            )
        return table

    def read_price_generation(
        self, *, relative_path: str, expected_sha256: str
    ) -> list[ParquetPriceRow]:
        """Fail-closed verified read of an immutable PRICE Parquet generation."""
        table = self._open_verified_table(
            relative_path=relative_path,
            expected_sha256=expected_sha256,
            expected_schema=PRICES_PARQUET_SCHEMA_V1,
        )
        rows: list[ParquetPriceRow] = []
        try:
            for idx, rec in enumerate(table.to_pylist()):
                rows.append(
                    ParquetPriceRow(
                        instrument_id=UUID(rec["instrument_id"]),
                        provider_id=UUID(rec["provider_id"]),
                        price_date=rec["price_date"],
                        price_timestamp=_ensure_utc(
                            rec["price_timestamp"], field_name="price_timestamp"
                        ),
                        interval=rec["interval"],
                        price_type=rec["price_type"],
                        is_adjusted=bool(rec["is_adjusted"]),
                        open_price=rec["open_price"],
                        high_price=rec["high_price"],
                        low_price=rec["low_price"],
                        close_price=rec["close_price"],
                        volume=rec["volume"],
                        currency=rec["currency"],
                        checksum_sha256=rec["checksum_sha256"],
                        fetched_at=_ensure_utc(rec["fetched_at"], field_name="fetched_at"),
                        row_id=idx,
                    )
                )
        except (ValueError, TypeError, KeyError, pa.ArrowException) as exc:
            raise InvalidFinancialValueError(
                f"Malformed Parquet row data in {relative_path}."
            ) from exc
        return rows

    def read_fx_generation(
        self, *, relative_path: str, expected_sha256: str
    ) -> list[ParquetFxRow]:
        """Fail-closed verified read of an immutable FX_RATES Parquet generation."""
        table = self._open_verified_table(
            relative_path=relative_path,
            expected_sha256=expected_sha256,
            expected_schema=FX_RATES_PARQUET_SCHEMA_V1,
        )
        rows: list[ParquetFxRow] = []
        try:
            for idx, rec in enumerate(table.to_pylist()):
                rows.append(
                    ParquetFxRow(
                        base_currency=rec["base_currency"],
                        quote_currency=rec["quote_currency"],
                        rate_date=rec["rate_date"],
                        rate_timestamp=_ensure_utc(
                            rec["rate_timestamp"], field_name="rate_timestamp"
                        ),
                        provider_id=UUID(rec["provider_id"]),
                        rate_type=rec["rate_type"],
                        rate=rec["rate"],
                        fetched_at=_ensure_utc(rec["fetched_at"], field_name="fetched_at"),
                        row_id=idx,
                    )
                )
        except (ValueError, TypeError, KeyError, pa.ArrowException) as exc:
            raise InvalidFinancialValueError(
                f"Malformed Parquet row data in {relative_path}."
            ) from exc
        return rows

    def cleanup_orphan_generations(
        self,
        *,
        referenced_relative_paths: set[str],
        stale_tmp_max_age_seconds: int = 3600,
        stale_gen_min_age_seconds: int = 0,
    ) -> int:
        """Delete unreferenced ``.parquet`` generations and stale ``.tmp_`` crash leftovers."""
        root = self._root_raw.resolve()
        if not root.exists():
            return 0
        now_ts = time.time()
        removed = 0
        for p in sorted(root.rglob("*.parquet")):
            if p.is_symlink():
                continue
            rel = p.relative_to(root).as_posix()
            if p.name.startswith(".tmp_"):
                lock_path = p.with_suffix(".lock")
                lock_fd = _acquire_nonblocking_lock(lock_path)
                if lock_fd is None:
                    # Active writer still holds the lock; never delete.
                    continue
                try:
                    try:
                        age = now_ts - p.stat().st_mtime
                    except OSError:
                        continue
                    if age >= stale_tmp_max_age_seconds:
                        self._resolve_safe_relative_path(rel).unlink(missing_ok=True)
                        removed += 1
                finally:
                    _release_lock_fd(lock_fd)
                continue
            if rel in referenced_relative_paths:
                continue
            if stale_gen_min_age_seconds > 0:
                try:
                    gen_age = now_ts - p.stat().st_mtime
                except OSError:
                    continue
                if gen_age < stale_gen_min_age_seconds:
                    continue
            self._resolve_safe_relative_path(rel).unlink(missing_ok=True)
            removed += 1
        # Reclaim aged .lock sidecars only under the stable coordination lock while
        # verifying no active writer holds the sidecar and .parquet is absent.
        coord_lock_path = self._resolve_safe_relative_path(".parquet_gc_coord.lock")
        for lp in sorted(root.rglob(".tmp_*.lock")):
            if lp.is_symlink():
                continue
            with _blocking_coord_lock(coord_lock_path):
                lock_fd = _acquire_nonblocking_lock(lp)
                if lock_fd is None:
                    continue
                should_unlink = False
                try:
                    if not lp.with_suffix(".parquet").exists():
                        try:
                            age = now_ts - lp.stat().st_mtime
                        except OSError:
                            age = -1
                        if age >= stale_tmp_max_age_seconds:
                            should_unlink = True
                finally:
                    _release_lock_fd(lock_fd)
                if should_unlink:
                    rel_lp = lp.relative_to(root).as_posix()
                    try:
                        self._resolve_safe_relative_path(rel_lp).unlink(missing_ok=True)
                    except OSError:
                        pass
        return removed


async def upsert_parquet_catalog_pointer(
    db: AsyncSession,
    *,
    artifact: WrittenGenerationArtifact,
    provider_id: UUID,
    partition_year: int,
    source_snapshot_at: datetime,
    instrument_id: UUID | None = None,
    interval: str | None = None,
    is_adjusted: bool = False,
    base_currency: str | None = None,
    quote_currency: str | None = None,
    rate_type: str | None = None,
) -> MarketDataParquetCatalog:
    """Atomically advance the PostgreSQL catalog pointer to a new immutable generation."""
    if artifact.dataset_kind == "PRICES":
        lock_key = f"PRICES:{instrument_id}:{provider_id}:{interval}:{int(is_adjusted)}:{partition_year}"
        stmt = select(MarketDataParquetCatalog).where(
            MarketDataParquetCatalog.dataset_kind == "PRICES",
            MarketDataParquetCatalog.instrument_id == instrument_id,
            MarketDataParquetCatalog.provider_id == provider_id,
            MarketDataParquetCatalog.interval == interval,
            MarketDataParquetCatalog.is_adjusted.is_(is_adjusted),
            MarketDataParquetCatalog.partition_year == partition_year,
        )
    else:
        base_u = (base_currency or "").upper()
        quote_u = (quote_currency or "").upper()
        lock_key = f"FX:{base_u}:{quote_u}:{provider_id}:{rate_type}:{partition_year}"
        stmt = select(MarketDataParquetCatalog).where(
            MarketDataParquetCatalog.dataset_kind == "FX_RATES",
            MarketDataParquetCatalog.base_currency == base_u,
            MarketDataParquetCatalog.quote_currency == quote_u,
            MarketDataParquetCatalog.provider_id == provider_id,
            MarketDataParquetCatalog.rate_type == rate_type,
            MarketDataParquetCatalog.partition_year == partition_year,
        )

    await db.execute(
        text(
            "SELECT pg_advisory_xact_lock("
            "hashtextextended('riaan:parquet_cat:' || :key, 0)"
            ")"
        ),
        {"key": lock_key},
    )
    existing = (await db.execute(stmt)).scalar_one_or_none()
    if existing is not None:
        existing.generation_id = artifact.generation_id
        existing.relative_path = artifact.relative_path
        existing.file_sha256 = artifact.file_sha256
        existing.file_size_bytes = artifact.file_size_bytes
        existing.row_count = artifact.row_count
        existing.min_date = artifact.min_date
        existing.max_date = artifact.max_date
        existing.min_timestamp = artifact.min_timestamp
        existing.max_timestamp = artifact.max_timestamp
        existing.schema_version = artifact.schema_version
        existing.source_snapshot_at = _ensure_utc(
            source_snapshot_at, field_name="source_snapshot_at"
        )
        await db.flush()
        return existing

    row = MarketDataParquetCatalog(
        dataset_kind=artifact.dataset_kind,
        instrument_id=instrument_id,
        base_currency=base_currency.upper() if base_currency else None,
        quote_currency=quote_currency.upper() if quote_currency else None,
        provider_id=provider_id,
        interval=interval,
        rate_type=rate_type,
        is_adjusted=is_adjusted if artifact.dataset_kind == "PRICES" else False,
        partition_year=partition_year,
        generation_id=artifact.generation_id,
        relative_path=artifact.relative_path,
        file_sha256=artifact.file_sha256,
        file_size_bytes=artifact.file_size_bytes,
        row_count=artifact.row_count,
        min_date=artifact.min_date,
        max_date=artifact.max_date,
        min_timestamp=artifact.min_timestamp,
        max_timestamp=artifact.max_timestamp,
        schema_version=artifact.schema_version,
        source_snapshot_at=_ensure_utc(
            source_snapshot_at, field_name="source_snapshot_at"
        ),
    )
    db.add(row)
    await db.flush()
    return row
