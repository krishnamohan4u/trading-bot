"""Backtest: Turtle signals traded with bought calls (up) and puts (down).

    .venv\\Scripts\\python -m app.options_directional --start 2018-01-01

Signals (same Turtle System 2 rules as the live stock strategy):
- close above the prior 55-day high  -> buy a CALL
- close below the prior 55-day low   -> buy a PUT   (only with --puts)
Exit when the opposite 20-day level breaks, the option loses `stop_loss_pct`
of its cost, or `exit_dte` trading days before expiry.

Option prices are MODELLED (no free history of real option prices exists):
Black-Scholes, volatility = 20-day realised volatility x `iv_mult` (options
usually price in more movement than recently realised), rate = 13-week T-bill.
Real implied volatility jumps around earnings and in sell-offs, so treat the
result as an estimate. Bought at model price + half the spread, sold at model
price - half the spread, plus 0.65 USD per contract.
"""
import argparse
import math

import numpy as np
import pandas as pd

from .backtest import _metrics, load_bars
from .config import load_config
from .options_backtest import _norm_cdf, _norm_ppf, load_raw_close

YEAR = 252
FEE = 0.65


def bs_price(kind, S, K, T, r, sigma):
    if T <= 0:
        return max(S - K, 0.0) if kind == "C" else max(K - S, 0.0)
    sq = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / sq
    d2 = d1 - sq
    if kind == "C":
        return S * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d2)
    return K * math.exp(-r * T) * _norm_cdf(-d2) - S * _norm_cdf(-d1)


def strike_for(kind, S, T, r, sigma, delta):
    """Strike giving |delta| = delta for a call or a put."""
    d1 = _norm_ppf(delta) if kind == "C" else -_norm_ppf(delta)
    return S * math.exp(-(d1 * sigma * math.sqrt(T) - (r + 0.5 * sigma * sigma) * T))


def run(cfg, start, end=None, puts=False, calls=True, delta=0.60, dte=63, exit_dte=15,
        iv_mult=1.15, spread_pct=4.0, stop_loss_pct=50.0, premium_pct=1.0, max_positions=5,
        max_new_per_day=2, initial=100_000.0, universe=None):
    symbols = universe or cfg["watchlist"]
    irx = load_raw_close("^IRX", start, end)
    data = {}
    for sym in symbols:
        df = load_bars(sym, start, end)
        if df.empty or len(df) < 120:
            continue
        c = df["close"]
        f = pd.DataFrame({
            "close": c,
            "hi55": df["high"].rolling(55).max().shift(1),
            "lo55": df["low"].rolling(55).min().shift(1),
            "hi20": df["high"].rolling(20).max().shift(1),
            "lo20": df["low"].rolling(20).min().shift(1),
            "vol": c.pct_change().rolling(20).std() * math.sqrt(YEAR),
            "r6": c / c.shift(126) - 1,
            "avgvol": df["volume"].rolling(30).mean(),
        })
        data[sym] = f
    days = load_bars("SPY", start, end).index
    days = days[days >= pd.Timestamp(start)]
    rate = irx.reindex(days).ffill().fillna(2.0) / 100

    cash, positions, trades, curve = initial, {}, [], []
    half = spread_pct / 200

    def value(p, day):
        row = data[p["sym"]].loc[day] if day in data[p["sym"]].index else None
        S = row["close"] if row is not None else p["last_S"]
        sigma = max((row["vol"] if row is not None and pd.notna(row["vol"]) else p["sigma"]) * iv_mult, 0.12)
        T = max(p["expiry_i"] - p["i_now"], 0) / YEAR
        return bs_price(p["kind"], S, p["K"], T, rate.loc[day], sigma), S

    for i, day in enumerate(days):
        # Mark and exit.
        for sym, p in list(positions.items()):
            p["i_now"] = i
            px, S = value(p, day)
            p["last_S"] = S
            row = data[sym].loc[day] if day in data[sym].index else None
            reason = None
            if px <= p["cost"] * (1 - stop_loss_pct / 100):
                reason = "option stop"
            elif p["expiry_i"] - i <= exit_dte:
                reason = "time (near expiry)"
            elif row is not None and p["kind"] == "C" and pd.notna(row["lo20"]) and S < row["lo20"]:
                reason = "turtle exit"
            elif row is not None and p["kind"] == "P" and pd.notna(row["hi20"]) and S > row["hi20"]:
                reason = "turtle exit"
            if reason:
                proceeds = p["n"] * 100 * px * (1 - half) - FEE * p["n"]
                cash += proceeds
                pnl = proceeds - p["paid"]
                trades.append({"sym": sym, "kind": p["kind"], "entry": p["entry_day"], "exit": day.date().isoformat(),
                               "paid": round(p["paid"], 2), "pnl": round(pnl, 2), "ret_pct": round(pnl / p["paid"] * 100, 1),
                               "reason": reason})
                del positions[sym]

        equity = cash + sum(p["n"] * 100 * value(p, day)[0] for p in positions.values())
        curve.append((day, equity))
        if i == len(days) - 1:
            break

        # New signals at today's close, bought at today's close (an approximation of "at the close / next open").
        slots = max_positions - len(positions)
        if slots <= 0:
            continue
        cands = []
        for sym, f in data.items():
            if sym in positions or day not in f.index:
                continue
            row = f.loc[day]
            if pd.isna(row["hi55"]) or pd.isna(row["vol"]) or (row["avgvol"] or 0) < 200_000:
                continue
            if calls and row["close"] > row["hi55"]:
                cands.append((row["r6"] if pd.notna(row["r6"]) else 0, sym, "C", row))
            elif puts and row["close"] < row["lo55"]:
                cands.append((-(row["r6"] if pd.notna(row["r6"]) else 0), sym, "P", row))
        cands.sort(key=lambda x: x[0], reverse=True)
        for _, sym, kind, row in cands[: min(slots, max_new_per_day)]:
            S, r = row["close"], rate.loc[day]
            sigma = max(row["vol"] * iv_mult, 0.12)
            T = dte / YEAR
            K = round(strike_for(kind, S, T, r, sigma, delta))
            px = bs_price(kind, S, K, T, r, sigma) * (1 + half)
            if px <= 0.05:
                continue
            budget = equity * premium_pct / 100
            n = int(budget / (px * 100))
            if n <= 0 or n * px * 100 + FEE * n > cash:
                continue
            paid = n * px * 100 + FEE * n
            cash -= paid
            positions[sym] = {"sym": sym, "kind": kind, "K": K, "n": n, "cost": px, "paid": paid,
                              "expiry_i": i + dte, "i_now": i, "sigma": row["vol"], "last_S": S,
                              "entry_day": day.date().isoformat()}

    series = pd.Series(dict(curve))
    pnl = np.array([t["pnl"] for t in trades]) if trades else np.array([0.0])
    wins = pnl[pnl > 0]
    return {
        "metrics": _metrics(series),
        "trades": len(trades),
        "win_rate": round(len(wins) / max(len(trades), 1) * 100, 1),
        "profit_factor": round(wins.sum() / -pnl[pnl <= 0].sum(), 2) if (pnl <= 0).any() and pnl[pnl <= 0].sum() < 0 else None,
        "avg_trade_ret_pct": round(float(np.mean([t["ret_pct"] for t in trades])), 1) if trades else 0,
        "reasons": pd.Series([t["reason"] for t in trades]).value_counts().to_dict() if trades else {},
        "trade_list": trades,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2018-01-01")
    ap.add_argument("--end", default=None)
    args = ap.parse_args()
    cfg = load_config()
    for label, kw in [("calls only", {}), ("calls + puts", {"puts": True}), ("puts only", {"puts": True, "calls": False})]:
        r = run(cfg, args.start, args.end, **kw)
        m = r["metrics"]
        print(f"{label:13} CAGR {m['cagr_pct']:6.2f}%  DD {m['max_drawdown_pct']:7.2f}%  Sharpe {m['sharpe']:5.2f}  "
              f"trades {r['trades']:4}  win {r['win_rate']:5.1f}%  avg/trade {r['avg_trade_ret_pct']:6.1f}%  "
              f"PF {r['profit_factor']}  {r['reasons']}")


if __name__ == "__main__":
    main()
