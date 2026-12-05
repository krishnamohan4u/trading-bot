"""Monthly ETF rotation strategies (backtest).

    .venv\\Scripts\\python -m app.rotation --start 2018-01-01

- gem:        Gary Antonacci's Global Equities Momentum ("Dual Momentum").
              Month end: if SPY's 12-month return beats T-bills (BIL), hold the
              better of SPY and EFA (international); otherwise hold AGG (bonds).
- faber_spy:  Meb Faber's timing rule on SPY: hold SPY while its month-end close
              is above its 10-month average, otherwise T-bills (BIL).
- faber_gtaa: Faber's 5-asset version: SPY, EFA, IEF, VNQ, DBC at 20% each, each
              held only while above its own 10-month average (else that 20% in BIL).

Signals use month-end closes; trades happen at the next session's open.
Costs: 0.10% of the value traded. Data: Yahoo Finance adjusted daily bars.
"""
import argparse

import pandas as pd

from .backtest import _metrics, load_bars

STRATEGIES = {
    "gem": ["SPY", "EFA", "AGG", "BIL"],
    "faber_spy": ["SPY", "BIL"],
    "faber_gtaa": ["SPY", "EFA", "IEF", "VNQ", "DBC", "BIL"],
}
COST = 0.001


def _ret(month_close: pd.DataFrame, sym: str, i: int, months: int) -> float:
    return month_close[sym].iloc[i] / month_close[sym].iloc[i - months] - 1.0


def target_weights(name: str, month_close: pd.DataFrame, i: int) -> dict:
    if name == "gem":
        spy, efa, bil = (_ret(month_close, s, i, 12) for s in ("SPY", "EFA", "BIL"))
        if spy > bil:
            return {"SPY": 1.0} if spy >= efa else {"EFA": 1.0}
        return {"AGG": 1.0}
    if name == "faber_spy":
        sma = month_close["SPY"].iloc[i - 9: i + 1].mean()
        return {"SPY": 1.0} if month_close["SPY"].iloc[i] > sma else {"BIL": 1.0}
    if name == "faber_gtaa":
        weights: dict = {}
        for sym in ("SPY", "EFA", "IEF", "VNQ", "DBC"):
            sma = month_close[sym].iloc[i - 9: i + 1].mean()
            key = sym if month_close[sym].iloc[i] > sma else "BIL"
            weights[key] = weights.get(key, 0.0) + 0.2
        return weights
    raise ValueError(name)


def run_rotation(name: str, start: str, end: str | None = None, initial: float = 100_000.0) -> dict:
    symbols = STRATEGIES[name]
    closes, opens = {}, {}
    for sym in symbols:
        df = load_bars(sym, start, end)
        closes[sym], opens[sym] = df["close"], df["open"]
    close = pd.DataFrame(closes).dropna()
    open_ = pd.DataFrame(opens).reindex(close.index)
    month_end = close.groupby(close.index.to_period("M")).tail(1)
    month_end_dates = set(month_end.index)

    days = close.index[close.index >= pd.Timestamp(start)]
    cash, shares = initial, {s: 0.0 for s in symbols}
    pending: dict | None = None
    holdings_log, curve = [], []

    for day in days:
        if pending is not None:  # rebalance at today's open
            value = cash + sum(shares[s] * open_.loc[day, s] for s in symbols)
            traded = sum(abs(pending.get(s, 0.0) * value - shares[s] * open_.loc[day, s]) for s in symbols)
            value -= traded * COST
            shares = {s: pending.get(s, 0.0) * value / open_.loc[day, s] for s in symbols}
            cash = 0.0
            holdings_log.append((day.date().isoformat(), pending))
            pending = None
        curve.append((day, cash + sum(shares[s] * close.loc[day, s] for s in symbols)))

        if day in month_end_dates:
            i = month_end.index.get_loc(day)
            if i >= 12:
                pending = target_weights(name, month_end, i)

    series = pd.Series(dict(curve))
    spy = close["SPY"].loc[series.index]
    changes = sum(1 for a, b in zip(holdings_log, holdings_log[1:]) if a[1] != b[1])
    return {
        "name": name,
        "period": f"{series.index[0].date()} to {series.index[-1].date()}",
        "strategy": _metrics(series),
        "spy_buy_and_hold": _metrics(spy / spy.iloc[0] * initial),
        "switches": changes,
        "months": len(holdings_log),
        "last_holding": holdings_log[-1][1] if holdings_log else {},
        "curve": series,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2018-01-01")
    ap.add_argument("--end", default=None)
    args = ap.parse_args()
    for name in STRATEGIES:
        r = run_rotation(name, args.start, args.end)
        s = r["strategy"]
        print(f"{name:11} CAGR {s['cagr_pct']:6.2f}%  DD {s['max_drawdown_pct']:7.2f}%  Sharpe {s['sharpe']:5.2f}  "
              f"switches {r['switches']:3}  now {r['last_holding']}")
    print(f"SPY hold    CAGR {r['spy_buy_and_hold']['cagr_pct']:6.2f}%  DD {r['spy_buy_and_hold']['max_drawdown_pct']:7.2f}%"
          f"  Sharpe {r['spy_buy_and_hold']['sharpe']:5.2f}")


if __name__ == "__main__":
    main()
