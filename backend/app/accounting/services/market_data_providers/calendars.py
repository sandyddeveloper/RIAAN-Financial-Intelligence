"""Exchange-calendar and DST-safe EOD timestamp normalization for equity providers (Phase A4.1)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

from app.accounting.services.market_data_providers.errors import ProviderDataValidationError

_IST = timezone(timedelta(hours=5, minutes=30), name="IST")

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


# Explicit NSE special trading sessions (open_ist, close_ist) and NSE-only holiday overrides
# where NSE diverges from the baseline XBOM calendar (e.g. Diwali Muhurat & Saturday DR/Budget sessions).
_NSE_SPECIAL_SESSIONS: dict[date, tuple[time, time]] = {
    date(2024, 3, 2): (time(9, 15), time(12, 30)),    # NSE Saturday DR live-site switch
    date(2024, 5, 18): (time(9, 15), time(12, 30)),   # NSE Saturday DR live-site switch
    date(2024, 11, 1): (time(18, 0), time(19, 0)),    # Diwali Muhurat Trading
    date(2025, 2, 1): (time(9, 15), time(15, 30)),    # Union Budget Saturday session
    date(2025, 10, 21): (time(13, 45), time(14, 45)), # Diwali Muhurat Trading
}
_NSE_EXTRA_HOLIDAYS: frozenset[date] = frozenset()


@lru_cache(maxsize=16)
def _get_calendar(calendar_code: str) -> xcals.ExchangeCalendar:
    base_code = "XBOM" if calendar_code == "XNSE" else calendar_code
    return xcals.get_calendar(base_code)


def resolve_exchange_calendar(exchange_code: str) -> tuple[str, xcals.ExchangeCalendar, str]:
    """Resolve an exchange code to ``(calendar_key, base_calendar, iana_tz)``.

    Fails closed for unsupported or unknown exchanges.
    """
    norm = (exchange_code or "").strip().upper()
    mapping = EXCHANGE_TO_CALENDAR.get(norm)
    if mapping is None:
        raise ProviderDataValidationError(
            f"Unsupported or unknown exchange code for calendar normalization: {exchange_code!r}."
        )
    cal_key, tz_name = mapping
    return cal_key, _get_calendar(cal_key), tz_name


def is_trading_session(exchange_code: str, session_date: date) -> bool:
    """Return True if ``session_date`` is a scheduled trading session on ``exchange_code``."""
    cal_key, cal, _ = resolve_exchange_calendar(exchange_code)
    if cal_key == "XNSE":
        if session_date in _NSE_EXTRA_HOLIDAYS:
            return False
        if session_date in _NSE_SPECIAL_SESSIONS:
            return True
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
        if session_date in _NSE_EXTRA_HOLIDAYS:
            raise ProviderDataValidationError(
                f"{session_date.isoformat()} is an NSE holiday."
            )
        if session_date in _NSE_SPECIAL_SESSIONS:
            _, close_ist = _NSE_SPECIAL_SESSIONS[session_date]
            return datetime.combine(session_date, close_ist, tzinfo=_IST).astimezone(timezone.utc)
    ts = pd.Timestamp(session_date.isoformat())
    if not cal.is_session(ts):
        raise ProviderDataValidationError(
            f"{session_date.isoformat()} is not a trading session on exchange {exchange_code!r}."
        )
    close_ts = cal.session_close(ts).tz_convert("UTC")
    return close_ts.to_pydatetime()
