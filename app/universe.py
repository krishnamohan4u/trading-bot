"""Rules-based watchlist: the pool's top N stocks by average dollar volume.

config.yaml:
    universe:
      mode: top_dollar_volume   # or "fixed" to use `watchlist` as is
      size: 50
      lookback_days: 63
      pool: [AAPL, MSFT, ...]   # candidates: large US companies

The choice is refreshed once a year (in January, or when the pool or size
changes) and cached in data/universe.json, so live trading picks stocks the
same way the backtest does, with no hindsight about which ones did well.
"""
import json
import logging
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)

CACHE = Path("data/universe.json")


def _rank(pool: list[str], size: int, lookback: int) -> list[str]:
    import yfinance as yf

    raw = yf.download(pool, period="6mo", auto_adjust=False, progress=False, group_by="ticker", threads=True)
    ranked = []
    for sym in pool:
        try:
            df = raw[sym].dropna().tail(lookback)
        except KeyError:
            continue
        if len(df) < lookback // 2:
            continue
        ranked.append((float((df["Close"] * df["Volume"]).mean()), sym))
    ranked.sort(reverse=True)
    return [s for _, s in ranked[:size]]


def live_watchlist(cfg: dict, today: date | None = None) -> list[str]:
    uni = cfg.get("universe") or {}
    fixed = list(dict.fromkeys(cfg.get("watchlist", [])))
    if uni.get("mode") != "top_dollar_volume" or not uni.get("pool"):
        return fixed
    today = today or date.today()
    pool = list(dict.fromkeys(uni["pool"]))
    size = int(uni.get("size", 50))
    lookback = int(uni.get("lookback_days", 63))
    key = {"pool": sorted(pool), "size": size, "lookback": lookback}

    cached = None
    if CACHE.exists():
        try:
            cached = json.loads(CACHE.read_text())
        except ValueError:
            cached = None
    if cached and cached.get("key") == key and cached.get("year") == today.year and cached.get("symbols"):
        return cached["symbols"]

    try:
        symbols = _rank(pool, size, lookback)
    except Exception as exc:  # network or data problem: keep trading the last list
        logger.warning("Universe refresh failed (%s); using the previous list.", exc)
        symbols = []
    if len(symbols) < size // 2:
        return (cached or {}).get("symbols") or fixed
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(json.dumps({"key": key, "year": today.year, "built": today.isoformat(),
                                 "symbols": symbols}, indent=1))
    logger.info("Universe refreshed: top %d of %d by dollar volume.", len(symbols), len(pool))
    return symbols
