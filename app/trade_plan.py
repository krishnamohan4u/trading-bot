"""Pure trade-planning rules shared by the live bot and the backtest.

No broker or network access here, so live trading and backtesting use
exactly the same stop, target, sizing and market-filter logic.
"""
import math
from typing import Optional

DEFAULT_EXITS = {
    "stop_atr_mult": 2.0,
    "max_stop_pct": 8.0,
    "take_profit_r": 2.0,
    "take_profit_pct": 0,  # fixed target, % above entry; overrides take_profit_r when > 0
    "trail_after_r": 1.0,
    "trail_atr_mult": 2.5,
    "max_hold_days": 20,
    "trend_exit_below_sma50": True,
}


def exits_cfg(cfg: dict) -> dict:
    """Defaults, then config `exits`, then the strategy's own `strategy.exits`."""
    merged = dict(DEFAULT_EXITS)
    merged.update(cfg.get("exits") or {})
    merged.update((cfg.get("strategy") or {}).get("exits") or {})
    return merged


def external_exits_cfg(cfg: dict) -> dict:
    """Stop/target settings for positions the bot did not open (top-level `exits` only)."""
    merged = dict(DEFAULT_EXITS)
    merged.update(cfg.get("exits") or {})
    return merged


def _valid(x: Optional[float]) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x) and x > 0


def compute_stop(entry: float, atr: Optional[float], exits: dict) -> float:
    """Stop `stop_atr_mult` ATRs below entry, but never more than `max_stop_pct` away."""
    floor = entry * (1.0 - float(exits["max_stop_pct"]) / 100.0)
    if not _valid(atr):
        return round(floor, 2)
    return round(max(entry - float(exits["stop_atr_mult"]) * atr, floor), 2)


def compute_target(entry: float, stop: float, exits: dict) -> Optional[float]:
    """Take-profit price: `take_profit_pct` above entry if set, else `take_profit_r` times the risk.

    None when both are 0 (exit by stop/trail/rules only).
    """
    pct = float(exits.get("take_profit_pct") or 0)
    if pct > 0:
        return round(entry * (1.0 + pct / 100.0), 2)
    r = float(exits.get("take_profit_r") or 0)
    if r <= 0:
        return None
    return round(entry + r * (entry - stop), 2)


def position_size(
    equity: float,
    risk_pct: float,
    entry: float,
    stop: float,
    max_position_pct: float,
) -> int:
    """Shares risking `risk_pct` of equity, capped at `max_position_pct` of equity."""
    if equity <= 0 or entry <= 0 or stop >= entry:
        return 0
    by_risk = int(equity * risk_pct / 100.0 / (entry - stop))
    by_value = int(equity * max_position_pct / 100.0 / entry)
    return max(0, min(by_risk, by_value))


def market_regime_ok(spy_indicators: dict) -> tuple[bool, str]:
    """New longs only while SPY trades above its 200-day average."""
    price = spy_indicators.get("current_price")
    sma_200 = spy_indicators.get("sma_200")
    if not (_valid(price) and _valid(sma_200)):
        return False, "SPY 200-day average unavailable"
    if price > sma_200:
        return True, f"SPY {price:.2f} above 200-day {sma_200:.2f}"
    return False, f"SPY {price:.2f} below 200-day {sma_200:.2f}"


def trailing_stop(
    entry: float,
    initial_stop: float,
    current_stop: float,
    highest_close: float,
    atr: Optional[float],
    exits: dict,
) -> float:
    """New stop level; only ever moves up.

    Once price has gained `trail_after_r` times the initial risk, the stop moves
    to at least breakeven and then trails `trail_atr_mult` ATRs below the
    highest close since entry.
    """
    risk = entry - initial_stop
    if risk <= 0 or highest_close < entry + float(exits["trail_after_r"]) * risk:
        return current_stop
    candidate = entry
    if _valid(atr):
        candidate = max(entry, highest_close - float(exits["trail_atr_mult"]) * atr)
    return round(max(current_stop, candidate), 2)
