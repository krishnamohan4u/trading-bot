"""Account-level risk checks for new trades. Pure functions: no broker or network.

Ideas from "How to Trade Options" (Unusual Whales), pages 5, 16-18:

- Correlation: trades that all need the same thing to happen are one trade.
  A new trade is grouped with every held position whose daily returns move
  closely with it, and the group's combined risk is capped.
- Stress test: before approving, show what the WHOLE account (core fund
  included) loses if SPY drops 5% or 10% tomorrow. A stop can't help on a
  gap, so this assumes nothing is sold before the drop.
- Expectancy: a win rate alone says little. win rate x average win minus
  loss rate x average loss is the average result per trade.
"""
import math
from typing import Iterable, Optional

import pandas as pd

DEFAULTS = {
    "correlation_threshold": 0.70,    # daily-return correlation that counts as "the same bet"
    "correlation_lookback_days": 63,  # about three months of trading days
    "max_correlated_risk_pct": 3.0,   # combined risk of a correlated group, % of equity; 0 = off
    "beta_lookback_days": 126,        # about six months
    "stress_drops_pct": [5.0, 10.0],  # SPY drops shown on every proposal
    "max_stress_loss_pct": 0.0,       # block if the account loss at the largest drop is above this; 0 = show only
    "min_trades_for_stats": 30,       # fewer closed trades than this: stats say "too few to trust"
}


def risk_checks_cfg(cfg: dict) -> dict:
    merged = dict(DEFAULTS)
    merged.update(cfg.get("risk_checks") or {})
    return merged


def _returns(closes: pd.Series, lookback: int) -> pd.Series:
    s = pd.Series(closes, dtype=float).dropna()
    return s.pct_change().dropna().tail(lookback)


def _aligned(a: pd.Series, b: pd.Series, lookback: int) -> Optional[pd.DataFrame]:
    """Daily returns of two close series on the dates they share."""
    ra = pd.Series(a, dtype=float).dropna().pct_change()
    rb = pd.Series(b, dtype=float).dropna().pct_change()
    df = pd.concat([ra, rb], axis=1, join="inner").dropna().tail(lookback)
    # Need enough overlap to mean anything (about a month).
    return df if len(df) >= 20 else None


def correlation(a: pd.Series, b: pd.Series, lookback: int = 63) -> Optional[float]:
    df = _aligned(a, b, lookback)
    if df is None:
        return None
    c = df.iloc[:, 0].corr(df.iloc[:, 1])
    return None if c is None or not math.isfinite(c) else float(c)


def beta(stock: pd.Series, spy: pd.Series, lookback: int = 126) -> Optional[float]:
    """How many % the stock moved, on average, per 1% move in SPY."""
    df = _aligned(stock, spy, lookback)
    if df is None:
        return None
    var = df.iloc[:, 1].var()
    if not var or not math.isfinite(var):
        return None
    b = df.iloc[:, 0].cov(df.iloc[:, 1]) / var
    return float(b) if math.isfinite(b) else None


def correlated_group(candidate_closes: pd.Series, held: Iterable[dict],
                     threshold: float, lookback: int) -> list[dict]:
    """Held positions that move with the candidate: [{symbol, correlation, risk_usd}]."""
    group = []
    for h in held:
        closes = h.get("closes")
        if closes is None:
            continue
        c = correlation(candidate_closes, closes, lookback)
        if c is not None and c >= threshold:
            group.append({"symbol": h["symbol"], "correlation": round(c, 2),
                          "risk_usd": float(h.get("risk_usd") or 0.0)})
    group.sort(key=lambda g: g["correlation"], reverse=True)
    return group


def size_within_group_cap(size: int, risk_per_share: float, group: list[dict],
                          equity: float, max_group_risk_pct: float) -> int:
    """Shares that keep the correlated group's risk under the cap (0 = no room).

    Never rounds up. With the cap off (0) the size is unchanged.
    """
    if max_group_risk_pct <= 0 or not group:
        return size
    if risk_per_share <= 0 or equity <= 0:
        return 0
    room = equity * max_group_risk_pct / 100.0 - sum(g["risk_usd"] for g in group)
    return max(0, min(size, int(room / risk_per_share)))


def stress_test(holdings: Iterable[dict], equity: float, drops_pct: Iterable[float]) -> list[dict]:
    """Account loss if SPY falls by each drop, from each holding's value and beta.

    holdings: [{symbol, value, beta}] for long stock and ETF positions. A
    missing beta counts as 1.0. A long position can't lose more than its value.
    Returns [{drop_pct, loss_usd, loss_pct}] (loss_usd > 0 means money lost).
    """
    holdings = list(holdings)
    out = []
    for drop in drops_pct:
        loss = 0.0
        for h in holdings:
            value = float(h.get("value") or 0.0)
            b = h.get("beta")
            b = 1.0 if b is None or not math.isfinite(b) else float(b)
            loss += min(value, value * b * float(drop) / 100.0)
        out.append({
            "drop_pct": float(drop),
            "loss_usd": round(loss, 2),
            "loss_pct": round(loss / equity * 100.0, 2) if equity > 0 else None,
        })
    return out


def stress_blocks(stress: list[dict], max_loss_pct: float) -> Optional[str]:
    """Reason to block, or None. Uses the largest drop."""
    if max_loss_pct <= 0 or not stress:
        return None
    worst = max(stress, key=lambda s: s["drop_pct"])
    if worst["loss_pct"] is not None and worst["loss_pct"] > max_loss_pct:
        return (f"account would lose {worst['loss_pct']:.1f}% if SPY fell "
                f"{worst['drop_pct']:.0f}% (limit {max_loss_pct:.1f}%)")
    return None


FILLED_STATUSES = {"PAPER_ORDER_FILLED", "PAPER_FILLED"}


def holdings_with_risk(items: Iterable[dict], registry: dict, allocator_symbols: set,
                       equity: float, default_risk_pct: float) -> list[dict]:
    """Long stock positions with their value, role and money at risk to the stop.

    items: [{symbol, qty, price}] from the broker portfolio.
    A bot position risks qty x (price - its current stop), never below 0 (a stop
    above entry locks in a gain). A position the bot didn't open counts as
    `default_risk_pct` of equity, but never more than its value.
    Core and T-bill holdings get risk 0 here: they are in the stress test but
    are not strategy trades.
    """
    stops = {}
    for p in registry.get("proposals", {}).values():
        if p.get("execution_status") in FILLED_STATUSES:
            stop = p.get("current_stop_price") or p.get("stop_price")
            if stop is not None:
                stops[str(p.get("symbol", "")).upper()] = float(stop)
    out = []
    for it in items:
        sym = str(it["symbol"]).upper()
        qty = float(it.get("qty") or 0)
        price = float(it.get("price") or 0)
        if qty <= 0 or price <= 0:
            continue
        value = qty * price
        if sym in allocator_symbols:
            role, risk = "core", 0.0
        elif sym in stops:
            role, risk = "trade", max(0.0, qty * (price - stops[sym]))
        else:
            role, risk = "trade", min(value, equity * default_risk_pct / 100.0)
        out.append({"symbol": sym, "qty": qty, "price": price, "value": value,
                    "role": role, "risk_usd": round(risk, 2)})
    return out


def expectancy(pnls: Iterable[float]) -> dict:
    """Win rate, average win and loss, and the average result per trade (page 5)."""
    pnls = [float(x) for x in pnls if x is not None and math.isfinite(float(x))]
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x <= 0]
    n = len(pnls)
    if n == 0:
        return {"count": 0, "win_rate_pct": None, "avg_win": None, "avg_loss": None,
                "expectancy": None, "needed_win_rate_pct": None}
    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = -sum(losses) / len(losses) if losses else 0.0
    win_rate = len(wins) / n
    # Page 16: the win rate this payoff needs to break even = loss / (loss + win).
    needed = avg_loss / (avg_loss + avg_win) * 100.0 if (avg_loss + avg_win) > 0 else None
    return {
        "count": n,
        "win_rate_pct": round(win_rate * 100.0, 1),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "expectancy": round(win_rate * avg_win - (1 - win_rate) * avg_loss, 2),
        "needed_win_rate_pct": round(needed, 1) if needed is not None else None,
    }
