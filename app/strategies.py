"""Strategy registry: entry rules, ranking and strategy-specific exits.

Live scanning, the exit monitor and the backtest all go through this module,
so whatever is selected in config.yaml (strategy.name) is exactly what was tested.

Each strategy:
- signal(ind, params, earnings_status) -> (passed, reason)
- score(ind) -> float           higher = taken first when slots are limited
- exit_signal(ind, pos, params) -> reason or None   checked on each completed day;
  live and backtest both exit at the next session's open.
Stops, targets and trailing come from the strategy's `exits` settings (trade_plan.py).
"""
import math
from typing import Callable, Optional

from .strategy import evaluate_trend_volume_swing_long


def _n(ind: dict, key: str) -> Optional[float]:
    v = ind.get(key)
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) else v


def _require(ind: dict, *keys) -> Optional[str]:
    missing = [k for k in keys if _n(ind, k) is None]
    return f"insufficient data: {', '.join(missing)}" if missing else None


def _liquid(ind: dict, params: dict) -> bool:
    return (_n(ind, "avg_volume_30d") or 0) >= float(params.get("min_avg_volume_30d", 500_000))


# ---------------------------------------------------------------- v1 (original)
def v1_signal(ind, params, earnings="PASS"):
    r = evaluate_trend_volume_swing_long(ind, earnings, params)
    return r["decision"] == "PASS", r["reason"]


def v1_exit(ind, pos, params):
    exits = params["_exits"]
    if exits.get("trend_exit_below_sma50", True):
        close, sma = _n(ind, "current_price"), _n(ind, "sma_50")
        if close and sma and close < sma:
            return f"trend exit: close {close:.2f} below 50-day {sma:.2f}"
    return None


# ---------------------------------------------------------------- pullback
def pullback_signal(ind, params, earnings="PASS"):
    """Short-term dip inside a long-term uptrend."""
    if (m := _require(ind, "current_price", "sma_200", "rsi_2", "sma_50")):
        return False, m
    close = _n(ind, "current_price")
    fails = []
    if close <= _n(ind, "sma_200"):
        fails.append("below 200-day")
    if params.get("require_sma50_above_sma200", True) and _n(ind, "sma_50") <= _n(ind, "sma_200"):
        fails.append("50-day below 200-day")
    if _n(ind, "rsi_2") > float(params.get("rsi2_max", 10)):
        fails.append(f"RSI(2) {_n(ind, 'rsi_2'):.0f} not oversold")
    if not _liquid(ind, params):
        fails.append("volume")
    if earnings != "PASS":
        fails.append("earnings")
    return (not fails), ("pullback in uptrend" if not fails else "failed: " + ", ".join(fails))


def pullback_score(ind):
    return -(_n(ind, "rsi_2") or 100.0)  # most oversold first


def pullback_exit(ind, pos, params):
    close, sma5 = _n(ind, "current_price"), _n(ind, "sma_5")
    if close and sma5 and close > sma5:
        return f"bounce exit: close {close:.2f} above 5-day {sma5:.2f}"
    return None


# ---------------------------------------------------------------- breakout
def breakout_signal(ind, params, earnings="PASS"):
    """Close at a new 50-day high while the long-term trend is up."""
    if (m := _require(ind, "current_price", "high_50_prev", "sma_50", "sma_200")):
        return False, m
    close = _n(ind, "current_price")
    fails = []
    if close <= _n(ind, "high_50_prev"):
        fails.append("no 50-day breakout")
    if not (_n(ind, "sma_50") > _n(ind, "sma_200") and close > _n(ind, "sma_200")):
        fails.append("trend not up")
    if not _liquid(ind, params):
        fails.append("volume")
    if earnings != "PASS":
        fails.append("earnings")
    return (not fails), ("50-day breakout" if not fails else "failed: " + ", ".join(fails))


def breakout_score(ind):
    return _n(ind, "return_6m_pct") or 0.0


def breakout_exit(ind, pos, params):
    close, low10 = _n(ind, "current_price"), _n(ind, "low_10_prev")
    if close and low10 and close < low10:
        return f"breakdown exit: close {close:.2f} below 10-day low {low10:.2f}"
    return None


# ---------------------------------------------------------------- momentum
def momentum_signal(ind, params, earnings="PASS"):
    """Strong 12-month trend (skipping the last month), price above its 100-day average."""
    if (m := _require(ind, "current_price", "return_12_1_pct", "sma_100", "sma_200")):
        return False, m
    close = _n(ind, "current_price")
    fails = []
    if _n(ind, "return_12_1_pct") < float(params.get("min_momentum_pct", 20)):
        fails.append("momentum too low")
    if close <= _n(ind, "sma_100") or close <= _n(ind, "sma_200"):
        fails.append("below 100/200-day")
    if not _liquid(ind, params):
        fails.append("volume")
    if earnings != "PASS":
        fails.append("earnings")
    return (not fails), ("strong 12-month momentum" if not fails else "failed: " + ", ".join(fails))


def momentum_score(ind):
    vol = _n(ind, "volatility_60d_pct") or 0.0
    return (_n(ind, "return_12_1_pct") or 0.0) / max(vol, 10.0)  # momentum per unit of volatility


def momentum_exit(ind, pos, params):
    close, sma = _n(ind, "current_price"), _n(ind, "sma_100")
    if close and sma and close < sma:
        return f"momentum exit: close {close:.2f} below 100-day {sma:.2f}"
    return None


class Strategy:
    def __init__(self, name, signal, score, exit_signal, description):
        self.name, self.description = name, description
        self._signal: Callable = signal
        self.score: Callable = score
        self._exit: Callable = exit_signal

    def signal(self, ind, params, earnings="PASS"):
        return self._signal(ind, params, earnings)

    def exit_signal(self, ind, pos, params, exits):
        return self._exit(ind, pos, {**params, "_exits": exits})


STRATEGIES = {
    "trend_volume_swing_long_v1": Strategy(
        "trend_volume_swing_long_v1", v1_signal,
        lambda ind: _n(ind, "return_3m_pct") or 0.0, v1_exit,
        "Original: above 50/200-day, 1-month gain in range, RSI(14) in range"),
    "pullback_v1": Strategy(
        "pullback_v1", pullback_signal, pullback_score, pullback_exit,
        "Buy a 2-day oversold dip (RSI(2)) in a stock above its 200-day; sell on the bounce"),
    "breakout_v1": Strategy(
        "breakout_v1", breakout_signal, breakout_score, breakout_exit,
        "Buy a close at a new 50-day high in an uptrend; trail the stop"),
    "momentum_v1": Strategy(
        "momentum_v1", momentum_signal, momentum_score, momentum_exit,
        "Hold the strongest 12-month trends; exit below the 100-day average"),
}


def get_strategy(cfg: dict) -> Strategy:
    name = cfg.get("strategy", {}).get("name", "trend_volume_swing_long_v1")
    if name not in STRATEGIES:
        raise ValueError(f"Unknown strategy {name!r}. Options: {', '.join(STRATEGIES)}")
    return STRATEGIES[name]
