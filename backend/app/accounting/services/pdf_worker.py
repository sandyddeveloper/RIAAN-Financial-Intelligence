"""Process-isolated, resource-bounded PDF text extraction worker for CAS imports.

Security & isolation model:
- Runs ``pypdf`` decryption and page text extraction inside a spawned subprocess.
- On Windows, creates and configures a Job Object with ``JOB_OBJECT_LIMIT_PROCESS_MEMORY``
  and ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` *before* spawning the worker, assigns the
  worker process to the Job Object, and only then signals ``ready_event`` so PDF parsing
  cannot begin before the hard memory limit is active.
- On POSIX, enforces ``RLIMIT_AS`` inside the worker before opening the PDF.
- Enforces wall-clock timeout, max pages, max per-page text bytes, and max total text bytes.
- Always terminates, reaps, and closes the worker and handles on failure or timeout.
- Note: Clearing Python ``str`` password references is best-effort only; Python strings
  cannot be reliably zeroized from memory.
"""

from __future__ import annotations

import asyncio
import ctypes
import io
import multiprocessing
import os
import sys
import time
from ctypes import wintypes
from multiprocessing.connection import Connection
from typing import Any

from app.accounting.errors import InvalidFinancialValueError, PdfPasswordError

PDF_PARSE_TIMEOUT_SECONDS: float = 15.0
PDF_WORKER_MEMORY_BYTES: int = 256 * 1024 * 1024  # 256 MiB Windows commit limit
PDF_POSIX_RLIMIT_AS_BYTES: int = 1024 * 1024 * 1024  # 1 GiB POSIX virtual-address ceiling
MAX_PDF_PAGES: int = 500
MAX_PDF_PAGE_TEXT_BYTES: int = 512 * 1024  # 512 KiB
MAX_PDF_TOTAL_TEXT_BYTES: int = 20 * 1024 * 1024  # 20 MiB

# Windows Job Object & Process constants
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
_JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS = 9
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_SYNCHRONIZE = 0x00100000


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _create_windows_memory_job(memory_limit_bytes: int) -> int:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")

    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = (
        _JOB_OBJECT_LIMIT_PROCESS_MEMORY | _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    )
    info.ProcessMemoryLimit = memory_limit_bytes

    ok = kernel32.SetInformationJobObject(
        job,
        _JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS,
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not ok:
        err = ctypes.get_last_error()
        kernel32.CloseHandle(job)
        raise OSError(err, "SetInformationJobObject failed")
    return int(job)


def _assign_pid_to_windows_job(job_handle: int, pid: int) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    proc_handle = kernel32.OpenProcess(
        _PROCESS_SET_QUOTA | _PROCESS_TERMINATE | _SYNCHRONIZE, False, pid
    )
    if not proc_handle:
        raise OSError(ctypes.get_last_error(), "OpenProcess failed")
    try:
        if not kernel32.AssignProcessToJobObject(job_handle, proc_handle):
            raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject failed")
    finally:
        kernel32.CloseHandle(proc_handle)


def _close_windows_handle(handle: int) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle(handle)


def _pdf_worker_main(
    data: bytes,
    password: str | None,
    max_pages: int,
    max_page_text_bytes: int,
    max_total_text_bytes: int,
    memory_limit_bytes: int,
    ready_event: Any,
    result_conn: Connection,
) -> None:
    """Spawned worker entrypoint: wait for parent readiness gate, apply limits, extract pages."""
    try:
        if not ready_event.wait(timeout=10.0):
            result_conn.send(("RESOURCE_LIMIT", "PDF worker readiness gate timed out."))
            return

        if os.name == "posix":
            import resource

            _, hard_as = resource.getrlimit(resource.RLIMIT_AS)
            target_as = max(memory_limit_bytes, PDF_POSIX_RLIMIT_AS_BYTES)
            if hard_as != resource.RLIM_INFINITY:
                target_as = min(target_as, hard_as)
            resource.setrlimit(resource.RLIMIT_AS, (target_as, target_as))

        from pypdf import PdfReader
        from pypdf.errors import PdfReadError, PdfStreamError

        try:
            reader = PdfReader(io.BytesIO(data), strict=False)
        except (PdfReadError, PdfStreamError, ValueError, TypeError, RecursionError):
            result_conn.send(("MALFORMED", "PDF document is malformed or unreadable."))
            return

        try:
            if reader.is_encrypted:
                if not password:
                    result_conn.send(("PASSWORD_REQUIRED", None))
                    return
                decrypt_status = reader.decrypt(password)
                # pypdf returns PasswordType.NOT_DECRYPTED (0) on failure, 1 or 2 on success
                if not decrypt_status:
                    result_conn.send(("PASSWORD_INVALID", None))
                    return
        except (PdfReadError, PdfStreamError, ValueError, TypeError):
            result_conn.send(("PASSWORD_INVALID", None))
            return
        finally:
            password = None  # Best-effort reference clearing

        try:
            num_pages = len(reader.pages)
        except (PdfReadError, PdfStreamError, ValueError, TypeError, RecursionError):
            result_conn.send(("MALFORMED", "PDF page tree is malformed or unreadable."))
            return

        if num_pages <= 0:
            result_conn.send(("MALFORMED", "PDF document contains no pages."))
            return
        if num_pages > max_pages:
            result_conn.send(
                (
                    "RESOURCE_LIMIT",
                    f"PDF exceeds maximum allowed page count ({max_pages}).",
                )
            )
            return

        pages: list[str] = []
        total_bytes = 0
        for idx, page in enumerate(reader.pages, start=1):
            try:
                text = page.extract_text() or ""
            except (PdfReadError, PdfStreamError, ValueError, TypeError, RecursionError):
                result_conn.send(
                    ("MALFORMED", f"PDF page {idx} could not be decoded safely.")
                )
                return

            page_bytes = len(text.encode("utf-8", errors="replace"))
            if page_bytes > max_page_text_bytes:
                result_conn.send(
                    (
                        "RESOURCE_LIMIT",
                        f"PDF page {idx} exceeds maximum extracted text limit.",
                    )
                )
                return
            total_bytes += page_bytes
            if total_bytes > max_total_text_bytes:
                result_conn.send(
                    (
                        "RESOURCE_LIMIT",
                        "PDF exceeds maximum total extracted text limit.",
                    )
                )
                return
            pages.append(text)

        result_conn.send(("OK", pages))
    except MemoryError:
        try:
            result_conn.send(("RESOURCE_LIMIT", "PDF extraction exceeded worker memory limit."))
        except Exception:
            pass
    except Exception:
        try:
            result_conn.send(("MALFORMED", "PDF document could not be processed."))
        except Exception:
            pass
    finally:
        try:
            result_conn.close()
        except Exception:
            pass


def extract_pdf_pages_isolated(
    *,
    data: bytes,
    password: str | None = None,
    timeout_seconds: float = PDF_PARSE_TIMEOUT_SECONDS,
    memory_limit_bytes: int = PDF_WORKER_MEMORY_BYTES,
    max_pages: int = MAX_PDF_PAGES,
    max_page_text_bytes: int = MAX_PDF_PAGE_TEXT_BYTES,
    max_total_text_bytes: int = MAX_PDF_TOTAL_TEXT_BYTES,
) -> list[str]:
    """Extract per-page text from PDF bytes in an isolated, resource-bounded worker."""
    if not data:
        raise InvalidFinancialValueError("PDF payload is empty.")

    ctx = multiprocessing.get_context("spawn")
    ready_event = ctx.Event()
    parent_conn, child_conn = ctx.Pipe(duplex=False)
    job_handle: int | None = None

    if sys.platform == "win32":
        job_handle = _create_windows_memory_job(memory_limit_bytes)

    proc = ctx.Process(
        target=_pdf_worker_main,
        args=(
            data,
            password,
            max_pages,
            max_page_text_bytes,
            max_total_text_bytes,
            memory_limit_bytes,
            ready_event,
            child_conn,
        ),
        daemon=True,
    )

    try:
        proc.start()
        child_conn.close()

        if sys.platform == "win32" and job_handle is not None and proc.pid is not None:
            _assign_pid_to_windows_job(job_handle, proc.pid)

        ready_event.set()

        deadline = time.monotonic() + timeout_seconds
        payload: tuple[str, Any] | None = None

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if parent_conn.poll(min(remaining, 0.2)):
                try:
                    payload = parent_conn.recv()
                except EOFError:
                    payload = None
                break
            if not proc.is_alive():
                if parent_conn.poll(0.05):
                    try:
                        payload = parent_conn.recv()
                    except EOFError:
                        payload = None
                break

        if payload is None:
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=2.0)
                raise InvalidFinancialValueError(
                    "PDF parsing exceeded execution time limit and was terminated."
                )
            proc.join(timeout=2.0)
            raise InvalidFinancialValueError(
                "PDF extraction worker terminated abnormally (possible memory or stream error)."
            )

        proc.join(timeout=2.0)
        status_code, value = payload
        if status_code == "OK":
            return list(value)
        if status_code == "PASSWORD_REQUIRED":
            raise PdfPasswordError(
                "PDF is password-protected; a valid X-PDF-Password header is required."
            )
        if status_code == "PASSWORD_INVALID":
            raise PdfPasswordError("Invalid X-PDF-Password for encrypted PDF.")
        raise InvalidFinancialValueError(str(value or "PDF document could not be parsed."))
    finally:
        password = None  # Best-effort reference clearing
        try:
            parent_conn.close()
        except Exception:
            pass
        try:
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=2.0)
        except Exception:
            pass
        try:
            proc.close()
        except Exception:
            pass
        if job_handle is not None:
            try:
                _close_windows_handle(job_handle)
            except Exception:
                pass


async def extract_pdf_pages_async(
    *,
    data: bytes,
    password: str | None = None,
    timeout_seconds: float = PDF_PARSE_TIMEOUT_SECONDS,
    memory_limit_bytes: int = PDF_WORKER_MEMORY_BYTES,
) -> list[str]:
    """Run ``extract_pdf_pages_isolated`` off the asyncio event loop."""
    return await asyncio.to_thread(
        extract_pdf_pages_isolated,
        data=data,
        password=password,
        timeout_seconds=timeout_seconds,
        memory_limit_bytes=memory_limit_bytes,
    )
