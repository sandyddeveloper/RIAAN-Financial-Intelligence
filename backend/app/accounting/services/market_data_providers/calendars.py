"""Exchange-calendar and DST-safe EOD timestamp normalization for equity providers (Phase A4.1)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

from app.accounting.services.market_data_providers.errors import ProviderDataValidationError

# Canonical & Yahoo Finance exchange codes -> (exchange_calendars code, IANA timezone)
EXCHANGE_TO_CALENDAR: dict[str, tuple[str, str]] = {
    # India
    "NSE": ("XBOM", "Asia/Kolkata"),
    "NSI": ("XBOM", "Asia/Kolkata"),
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


def resolve_exchange_calendar(exchange_code: str) -> tuple[xcals.ExchangeCalendar, str]:
    """Resolve an exchange code to its exchange_calendars instance and IANA timezone.

    Fails closed for unsupported or unknown exchanges.
    """
    norm = (exchange_code or "").strip().upper()
    mapping = EXCHANGE_TO_CALENDAR.get(norm)
    if mapping is None:
        raise ProviderDataValidationError(
            f"Unsupported or unknown exchange code for calendar normalization: {exchange_code!r}."
        )
    cal_code, tz_name = mapping
    return _get_calendar(cal_code), tz_name


def is_trading_session(exchange_code: str, session_date: date) -> bool:
    """Return True if ``session_date`` is a scheduled trading session on ``exchange_code``."""
    cal, _ = resolve_exchange_calendar(exchange_code)
    ts = pd.Timestamp(session_date.isoformat())
    return bool(cal.is_session(ts))


def session_date_from_epoch(exchange_code: str, epoch_seconds: int | float) -> date:
    """Derive the local exchange trading session date from a Unix UTC timestamp."""
    _, tz_name = resolve_exchange_calendar(exchange_code)
    dt_utc = datetime.fromtimestamp(float(epoch_seconds), tz=timezone.utc)
    return dt_utc.astimezone(ZoneInfo(tz_name)).date()


def session_close_utc(exchange_code: str, session_date: date) -> datetime:
    """Return the exact UTC closing timestamp (handling DST & early closes) for ``session_date``."""
    cal, _ = resolve_exchange_calendar(exchange_code)
    ts = pd.Timestamp(session_date.isoformat())
    if not cal.is_session(ts):
        raise ProviderDataValidationError(
            f"{session_date.isoformat()} is not a trading session on exchange {exchange_code!r}."
        )
    close_ts = cal.session_close(ts).tz_convert("UTC")
    return close_ts.to_pydatetime()
