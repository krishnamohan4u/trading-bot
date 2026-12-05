"""Earnings-date gate: no new entries within N days before an earnings report.

Uses Yahoo Finance (yfinance) because IBKR's earnings calendar needs a paid
fundamentals subscription. Results are cached per day in data/earnings_cache.json.
"""
import json
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

CACHE_FILE = Path(__file__).resolve().parent.parent / "data" / "earnings_cache.json"


def _load_cache() -> dict:
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_cache(cache: dict) -> None:
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    CACHE_FILE.write_text(json.dumps(cache, indent=1), encoding="utf-8")


def _fetch_next_earnings(symbol: str) -> tuple[Optional[str], bool]:
    """Return (next earnings date ISO or None, lookup_ok)."""
    import yfinance as yf

    try:
        ticker = yf.Ticker(symbol)
        quote_type = (ticker.get_info() or {}).get("quoteType", "")
        if quote_type and quote_type.upper() != "EQUITY":
            return None, True  # ETFs and funds have no earnings
        calendar = ticker.calendar or {}
        dates = calendar.get("Earnings Date") or []
    except Exception as exc:
        logger.warning("Earnings lookup failed for %s: %s", symbol, exc)
        return None, False

    upcoming = sorted(
        d if isinstance(d, date) else datetime.fromisoformat(str(d)).date()
        for d in dates
    )
    upcoming = [d for d in upcoming if d >= date.today()]
    return (upcoming[0].isoformat() if upcoming else None), True


def next_earnings(symbol: str) -> tuple[Optional[str], bool]:
    cache = _load_cache()
    today = date.today().isoformat()
    entry = cache.get(symbol.upper())
    if entry and entry.get("checked") == today:
        return entry.get("next"), entry.get("ok", True)

    nxt, ok = _fetch_next_earnings(symbol)
    cache[symbol.upper()] = {"checked": today, "next": nxt, "ok": ok}
    _save_cache(cache)
    return nxt, ok


def earnings_status(symbol: str, block_days: int, unknown_blocks: bool = False) -> tuple[str, str]:
    """Return ("PASS" or "BLOCKED", detail) for the strategy's earnings rule."""
    nxt, ok = next_earnings(symbol)
    if not ok:
        return ("BLOCKED" if unknown_blocks else "PASS"), "earnings date unknown"
    if nxt is None:
        return "PASS", "no upcoming earnings"
    days = (date.fromisoformat(nxt) - date.today()).days
    if days <= block_days:
        return "BLOCKED", f"earnings in {days} days ({nxt})"
    return "PASS", f"earnings {nxt}"
