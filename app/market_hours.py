"""NYSE trading days and hours (holidays and early closes included)."""
from datetime import date, datetime, timezone
from functools import lru_cache
from typing import Optional
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")


@lru_cache(maxsize=64)
def _session(day: date) -> Optional[tuple[datetime, datetime]]:
    import pandas_market_calendars as mcal

    schedule = mcal.get_calendar("NYSE").schedule(start_date=day, end_date=day)
    if schedule.empty:
        return None
    row = schedule.iloc[0]
    return row["market_open"].to_pydatetime(), row["market_close"].to_pydatetime()


def now_ny() -> datetime:
    return datetime.now(timezone.utc).astimezone(NY)


def is_trading_day(day: Optional[date] = None) -> bool:
    return _session(day or now_ny().date()) is not None


def market_close_ny(day: Optional[date] = None) -> Optional[datetime]:
    """Closing time in New York (13:00 on half days), or None when the market is shut all day."""
    session = _session(day or now_ny().date())
    return session[1].astimezone(NY) if session else None


def closes_early(day: Optional[date] = None) -> bool:
    close = market_close_ny(day)
    return close is not None and close.hour < 16


def is_market_open(at: Optional[datetime] = None) -> bool:
    at = at or datetime.now(timezone.utc)
    session = _session(at.astimezone(NY).date())
    return bool(session) and session[0] <= at <= session[1]
