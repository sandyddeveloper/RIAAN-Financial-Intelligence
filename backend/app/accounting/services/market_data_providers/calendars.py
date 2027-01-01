"""Exchange-calendar and DST-safe EOD timestamp normalization for equity providers (Phase A4.1)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

from app.accounting.services.market_data_providers.errors import ProviderDataValidationError

_IST = timezone(timedelta(hours=5, minutes=30), name="IST")

# Versioned authoritative NSE Equity (CM) calendar dataset from official NSE circulars:
# - 2024: NSE Circular 154/2023
# - 2025: NSE Circular 170/2024
# - 2026: NSE Circular 172/2025 (and Muhurat Trading Circular 149/2026)
# Uncovered dates outside [NSE_CALENDAR_START, NSE_CALENDAR_END] fail closed.
NSE_CALENDAR_VERSION = "nse_cm_2024_2026_v2"
NSE_CALENDAR_START = date(2024, 1, 1)
NSE_CALENDAR_END = date(2026, 12, 31)
_NSE_STANDARD_CLOSE_IST = time(15, 30)

# Official NSE CM full-day weekday closures (excluding Muhurat Trading dates which have special sessions)
_NSE_HOLIDAYS: frozenset[date] = frozenset(
    {
        # 2024 (NSE Circular 154/2023)
        date(2024, 1, 26),
        date(2024, 3, 8),
        date(2024, 3, 25),
        date(2024, 3, 29),
        date(2024, 4, 11),
        date(2024, 4, 17),
        date(2024, 5, 1),
        date(2024, 6, 17),
        date(2024, 7, 17),
        date(2024, 8, 15),
        date(2024, 10, 2),
        date(2024, 11, 15),
        date(2024, 12, 25),
        # 2025 (NSE Circular 170/2024)
        date(2025, 2, 26),
        date(2025, 3, 14),
        date(2025, 3, 31),
        date(2025, 4, 10),
        date(2025, 4, 14),
        date(2025, 4, 18),
        date(2025, 5, 1),
        date(2025, 8, 15),
        date(2025, 8, 27),
        date(2025, 10, 2),
        date(2025, 10, 22),
        date(2025, 11, 5),
        date(2025, 12, 25),
        # 2026 (NSE Circular 172/2025)
        date(2026, 1, 26),
        date(2026, 3, 3),
        date(2026, 3, 26),
        date(2026, 3, 31),
        date(2026, 4, 3),
        date(2026, 4, 14),
        date(2026, 5, 1),
        date(2026, 5, 28),
        date(2026, 6, 26),
        date(2026, 9, 14),
        date(2026, 10, 2),
        date(2026, 10, 20),
        date(2026, 11, 10),
        date(2026, 11, 24),
        date(2026, 12, 25),
    }
)

# Official NSE CM special trading sessions (open_ist, close_ist)
_NSE_SPECIAL_SESSIONS: dict[date, tuple[time, time]] = {
    date(2024, 3, 2): (time(9, 15), time(12, 30)),    # Saturday DR live-site switch
    date(2024, 5, 18): (time(9, 15), time(12, 30)),   # Saturday DR live-site switch
    date(2024, 11, 1): (time(18, 0), time(19, 0)),    # Diwali Muhurat Trading
    date(2025, 2, 1): (time(9, 15), time(15, 30)),    # Union Budget Saturday session
    date(2025, 10, 21): (time(13, 45), time(14, 45)), # Diwali Muhurat Trading
    date(2026, 11, 8): (time(14, 20), time(15, 40)),  # Diwali Muhurat Trading (Circular 149/2026)
}

# Canonical & Yahoo Finance exchange codes -> (calendar key, IANA timezone)
# NOTE: XNSE is our explicit NSE calendar (not aliased blindly to BSE/XBOM).
EXCHANGE_TO_CALENDAR: dict[str, tuple[str, str]] = {
    # India (NSE distinct from BSE)
    "NSE": ("XNSE", "Asia/Kolkata"),
    "NSI": ("XNSE", "Asia/Kolkata"),
    "BSE": ("XBOM", "Asia/Kolkata"),
    "BOM": ("XBOM", "Asia/Kolkata"),
    # United States
    "NYSE": ("XNYS", "America/New_York"),
    "NYQ": ("XNYS", "America/New_York"),
    "NASDAQ": ("XNYS", "America/New_York"),
    "NMS": ("XNYS", "America/New_York"),
    "NGM": ("XNYS", "America/New_York"),
    "NCM": ("XNYS", "America/New_York"),
    "AMEX": ("XNYS", "America/New_York"),
    "ASE": ("XNYS", "America/New_York"),
    "PCX": ("XNYS", "America/New_York"),
    # United Kingdom & Europe
    "LSE": ("XLON", "Europe/London"),
    "LON": ("XLON", "Europe/London"),
    "XETRA": ("XFRA", "Europe/Berlin"),
    "GER": ("XFRA", "Europe/Berlin"),
    "FRA": ("XFRA", "Europe/Berlin"),
    "EURONEXT": ("XPAR", "Europe/Paris"),
    "PAR": ("XPAR", "Europe/Paris"),
    "AMS": ("XAMS", "Europe/Amsterdam"),
    # Asia-Pacific
    "SGX": ("XSES", "Asia/Singapore"),
    "SES": ("XSES", "Asia/Singapore"),
    "HKEX": ("XHKG", "Asia/Hong_Kong"),
    "HKG": ("XHKG", "Asia/Hong_Kong"),
    "TSE": ("XTKS", "Asia/Tokyo"),
    "TYO": ("XTKS", "Asia/Tokyo"),
    "JPX": ("XTKS", "Asia/Tokyo"),
}


@lru_cache(maxsize=16)
def _get_calendar(calendar_code: str) -> xcals.ExchangeCalendar:
    return xcals.get_calendar(calendar_code)


def _ensure_nse_covered(session_date: date) -> None:
    if not (NSE_CALENDAR_START <= session_date <= NSE_CALENDAR_END):
        raise ProviderDataValidationError(
            f"NSE calendar ({NSE_CALENDAR_VERSION}) covers "
            f"{NSE_CALENDAR_START.isoformat()}..{NSE_CALENDAR_END.isoformat()}; "
            f"uncovered date {session_date.isoformat()}."
        )


def resolve_exchange_calendar(exchange_code: str) -> tuple[str, xcals.ExchangeCalendar | None, str]:
    """Resolve an exchange code to ``(calendar_key, exchange_calendars_or_none, iana_tz)``.

    ``XNSE`` uses the independent versioned NSE dataset (never ``XBOM``).
    Fails closed for unsupported or unknown exchanges.
    """
    norm = (exchange_code or "").strip().upper()
    mapping = EXCHANGE_TO_CALENDAR.get(norm)
    if mapping is None:
        raise ProviderDataValidationError(
            f"Unsupported or unknown exchange code for calendar normalization: {exchange_code!r}."
        )
    cal_key, tz_name = mapping
    if cal_key == "XNSE":
        return cal_key, None, tz_name
    return cal_key, _get_calendar(cal_key), tz_name


def is_trading_session(exchange_code: str, session_date: date) -> bool:
    """Return True if ``session_date`` is a scheduled trading session on ``exchange_code``."""
    cal_key, cal, _ = resolve_exchange_calendar(exchange_code)
    if cal_key == "XNSE":
        _ensure_nse_covered(session_date)
        if session_date in _NSE_SPECIAL_SESSIONS:
            return True
        if session_date in _NSE_HOLIDAYS:
            return False
        return session_date.weekday() < 5
    assert cal is not None
    ts = pd.Timestamp(session_date.isoformat())
    return bool(cal.is_session(ts))


def session_date_from_epoch(exchange_code: str, epoch_seconds: int | float) -> date:
    """Derive the local exchange trading session date from a Unix UTC timestamp."""
    _, _, tz_name = resolve_exchange_calendar(exchange_code)
    dt_utc = datetime.fromtimestamp(float(epoch_seconds), tz=timezone.utc)
    return dt_utc.astimezone(ZoneInfo(tz_name)).date()


def session_close_utc(exchange_code: str, session_date: date) -> datetime:
    """Return the exact UTC closing timestamp (handling DST, early closes & NSE special sessions)."""
    cal_key, cal, _ = resolve_exchange_calendar(exchange_code)
    if cal_key == "XNSE":
        _ensure_nse_covered(session_date)
        if session_date in _NSE_SPECIAL_SESSIONS:
            _, close_ist = _NSE_SPECIAL_SESSIONS[session_date]
            return datetime.combine(session_date, close_ist, tzinfo=_IST).astimezone(timezone.utc)
        if session_date in _NSE_HOLIDAYS or session_date.weekday() >= 5:
            raise ProviderDataValidationError(
                f"{session_date.isoformat()} is not an NSE trading session ({NSE_CALENDAR_VERSION})."
            )
        return datetime.combine(session_date, _NSE_STANDARD_CLOSE_IST, tzinfo=_IST).astimezone(
            timezone.utc
        )
    assert cal is not None
    ts = pd.Timestamp(session_date.isoformat())
    if not cal.is_session(ts):
        raise ProviderDataValidationError(
            f"{session_date.isoformat()} is not a trading session on exchange {exchange_code!r}."
        )
    close_ts = cal.session_close(ts).tz_convert("UTC")
    return close_ts.to_pydatetime()
