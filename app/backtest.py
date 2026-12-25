"""Backtest the live strategy on daily history.

    .venv\\Scripts\\python -m app.backtest --start 2018-01-01
    .venv\\Scripts\\python -m app.backtest --start 2018-01-01 --end 2022-12-31   # tune period
    .venv\\Scripts\\python -m app.backtest --start 2023-01-01                    # check period
    .venv\\Scripts\\python -m app.backtest --no-market-filter                    # compare

Uses the same code as live trading: indicators (data.indicator_frame),
rules (strategy.py), stops/targets/trailing/sizing/market filter
(trade_plan.py), and the risk limits in config.yaml.

Simulation, one step per trading day:
- Evening of day t: rules evaluated on data up to t. Candidates ranked by
  3-month return (same order as live auto mode).
- Day t+1: limit buy at day t's close; fills at min(open, limit) if the low
  reaches it. Stop and take-profit start working the same day.
- Exits: gap below stop -> exit at open; stop hit -> stop price; target hit ->
  target price (if both are hit in one day, the stop is assumed first);
  time exit and trend exit at the close; stop trails at each close.
- Costs: IBKR fixed commission (0.005 USD/share, min 1 USD) and 0.05% slippage.

Not modelled: the earnings-date rule (no historical earnings calendar) and
the live-entry-drift check. Data: Yahoo Finance daily bars, split- and
dividend-adjusted, cached in data/bars/.
"""
import argparse
import json
import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from .config import load_config
from .allocator_symbols import core_floor_pct
from .data import indicator_frame
from .strategies import get_strategy, market_context
from .trade_plan import (
    compute_stop,
    compute_target,
    exits_cfg,
    market_regime_ok,
    position_size,
    trailing_stop,
)

BASE = Path(__file__).resolve().parent.parent
BARS_DIR = BASE / "data" / "bars"
RESULTS_DIR = BASE / "data" / "backtests"
SLIPPAGE = 0.0005
WARMUP_DAYS = 420  # calendar days of history before --start for the 200-day average


def commission(shares: int) -> float:
    return max(1.0, 0.005 * shares)


def load_bars(symbol: str, start: str, end: str | None, refresh: bool = False) -> pd.DataFrame:
    """Daily OHLCV from Yahoo, cached per symbol in data/bars/<symbol>.csv."""
    BARS_DIR.mkdir(parents=True, exist_ok=True)
    path = BARS_DIR / f"{symbol}.csv"
    need_start = pd.Timestamp(start) - pd.Timedelta(days=WARMUP_DAYS)
    df = None
    if path.exists() and not refresh:
        df = pd.read_csv(path, index_col=0, parse_dates=True)
        stale = df.index.max() < pd.Timestamp(date.today()) - pd.Timedelta(days=4)
        if df.index.min() > need_start + pd.Timedelta(days=7) or stale:
            df = None
    if df is None:
        import yfinance as yf

        raw = yf.download(symbol, start=need_start.strftime("%Y-%m-%d"), auto_adjust=True,
                          progress=False, multi_level_index=False)
        if raw.empty:
            return pd.DataFrame()
        df = raw.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna()
        df.index = pd.to_datetime(df.index).tz_localize(None)
        df.to_csv(path)
    if end:
        df = df[df.index <= pd.Timestamp(end)]
    return df


@dataclass
class Position:
    symbol: str
    shares: int
    entry: float
    initial_stop: float
    stop: float
    target: float | None
    entry_date: pd.Timestamp
    highest_close: float
    entry_cost: float
    exit_next: str | None = None  # rule exit signalled at the close: sell at the next open
    units: int = 1                # pyramiding: units held so far
    unit_shares: int = 0
    n_atr: float | None = None    # ATR at the first entry (the Turtles' "N")
    next_add: float | None = None  # price that triggers the next unit


PORTFOLIO_DEFAULTS = {
    "idle_cash": "none",       # none | tbills (earn BIL's return) | spy (earn SPY's return)
    "core_spy_pct": 0.0,       # % of equity held in SPY permanently, rebalanced monthly
    "core_min_pct": 0.0,       # sell core SPY down to this % to pay for a trade (0 = never)
    "pyramid_units": 1,        # max units per position (1 = no pyramiding; Turtles used 4)
    "pyramid_step_atr": 0.5,   # add a unit every 0.5 N above the last entry
}


ENTRY_MODES = ("next_day", "intraday", "same_close")


def run_backtest(cfg: dict, start: str, end: str | None = None, market_filter: bool | None = None,
                 refresh: bool = False, initial_equity: float = 100_000.0, verbose: bool = True,
                 entry_mode: str = "next_day", blocked=None) -> dict:
    """entry_mode: when a breakout is bought.
    - next_day:   signal at the close, limit buy at that close the next day (default).
    - same_close: signal at the close, bought at that close (one scan just before the close).
    - intraday:   bought as soon as the price crosses the prior 55-day high during the day
                  (repeated scans): at the open if it gaps above, else at the level.
    blocked(sym, day) -> True skips a new entry (e.g. the earnings rule)."""
    if entry_mode not in ENTRY_MODES:
        raise ValueError(f"entry_mode must be one of {ENTRY_MODES}")
    params = dict(cfg.get("strategy", {}).get("params", {}))
    if market_filter is not None:
        params["market_filter"] = market_filter
    exits = exits_cfg(cfg)
    risk = cfg.get("risk", {})
    strat = get_strategy(cfg)
    symbols = list(dict.fromkeys(cfg.get("watchlist", [])))
    pf = {**PORTFOLIO_DEFAULTS, **(cfg.get("portfolio") or {})}
    vehicle = {"tbills": "BIL", "spy": "SPY"}.get(pf["idle_cash"])
    core_pct = float(pf["core_spy_pct"]) / 100.0
    core_floor = core_floor_pct(pf)
    max_units = int(pf["pyramid_units"])
    step = float(pf["pyramid_step_atr"])

    uni = cfg.get("universe") or {}
    uni_size = int(uni.get("size", 0)) if uni.get("mode") == "top_dollar_volume" else 0
    if uni_size:
        from .universe import pool_symbols

        symbols = pool_symbols(uni) or symbols
    active: set[str] = set(symbols)
    active_year = None

    frames, ind = {}, {}
    for sym in sorted(set(symbols) | {"SPY", "BIL"}):
        df = load_bars(sym, start, end, refresh)
        if df.empty or len(df) < 220:
            if verbose:
                print(f"  skip {sym}: not enough data")
            continue
        frames[sym] = df
        ind[sym] = indicator_frame(df)
    if "SPY" not in frames:
        raise RuntimeError("SPY data is required (market filter and benchmark).")

    days = frames["SPY"].index[(frames["SPY"].index >= pd.Timestamp(start))]
    cash = initial_equity
    core_shares = 0.0
    last_core_month = None
    positions: dict[str, Position] = {}
    pending: list[dict] = []  # entry orders placed the evening before
    trades, equity_curve = [], []

    def mark_to_market(day) -> float:
        value = cash + core_shares * frames["SPY"]["close"].asof(day)
        for p in positions.values():
            df = frames[p.symbol]
            px = df["close"].asof(day)
            value += p.shares * px
        return value

    def close(p: Position, day, price: float, reason: str):
        nonlocal cash
        price = price * (1 - SLIPPAGE)
        proceeds = p.shares * price - commission(p.shares)
        cash += proceeds
        pnl = proceeds - p.entry_cost
        risk_per_share = p.entry - p.initial_stop
        trades.append({
            "symbol": p.symbol, "entry_date": p.entry_date.date().isoformat(), "entry": round(p.entry, 2),
            "exit_date": day.date().isoformat(), "exit": round(price, 2), "shares": p.shares,
            "pnl": round(pnl, 2), "r": round((price - p.entry) / risk_per_share, 2) if risk_per_share > 0 else None,
            "days": int(((frames[p.symbol].index > p.entry_date) & (frames[p.symbol].index <= day)).sum()),
            "reason": reason,
        })
        del positions[p.symbol]

    def fund(cost: float, day, spy_px: float) -> None:
        """Like live (allocator.raise_cash): sell core SPY for a trade, if that covers it above the floor."""
        nonlocal cash, core_shares
        if core_floor is None or cost <= cash:
            return
        sell = (cost - cash) / (spy_px * (1 - SLIPPAGE))
        if sell <= core_shares - mark_to_market(day) * core_floor / 100 / spy_px:
            core_shares -= sell
            cash = cost

    def buy(order: dict, day, price: float) -> None:
        nonlocal cash
        sym = order["symbol"]
        fill = price * (1 + SLIPPAGE)
        shares = order["shares"]
        cost = shares * fill + commission(shares)
        fund(cost, day, frames["SPY"].loc[day, "close" if entry_mode == "same_close" else "open"])
        if cost > cash:
            shares = int((cash - 1) / fill)
            if shares <= 0:
                return
            cost = shares * fill + commission(shares)
        cash -= cost
        n_atr = order.get("atr")
        positions[sym] = Position(
            sym, shares, fill, order["stop"], order["stop"], order["target"], day,
            frames[sym].loc[day, "close"], cost, unit_shares=shares, n_atr=n_atr,
            next_add=(fill + step * n_atr) if (max_units > 1 and n_atr) else None,
        )

    def enter_intraday(day, prev) -> None:
        """Breakouts during `day`, judged on data up to `prev` (the level is known in the morning)."""
        if params.get("market_filter", True) and not market_regime_ok(ind["SPY"].loc[prev].to_dict())[0]:
            return
        slots = int(risk.get("max_open_positions", 2)) - len(positions)
        if slots <= 0:
            return
        equity_now = mark_to_market(prev)
        exposure = sum(p.shares * frames[p.symbol]["close"].asof(prev) for p in positions.values())
        spy_context = market_context(ind["SPY"].loc[prev].to_dict())
        hits = []
        for sym in symbols:
            if sym in positions or sym not in active or sym not in ind or day not in ind[sym].index \
                    or prev not in ind[sym].index:
                continue
            row, bar = ind[sym].loc[day], frames[sym].loc[day]
            level = row["high_55_prev"]  # prior 55-day high, excluding today
            if pd.isna(level) or bar["high"] <= level:
                continue
            entry_px = max(bar["open"], level)
            past = {k: (None if pd.isna(v) else float(v)) for k, v in ind[sym].loc[prev].items()}
            past.update(spy_context)
            past["current_price"], past["high_55_prev"] = float(entry_px) * 1.0001, float(level)
            if not strat.signal(past, params)[0] or (blocked and blocked(sym, day)):
                continue
            # Earlier breakouts are seen first: gaps at the open, then the rest by strength.
            hits.append((bar["open"] > level, strat.score(past), sym, past, float(entry_px)))
        hits.sort(reverse=True)
        for _, _, sym, past, entry_px in hits[: min(slots, int(risk.get("max_new_trades_per_day", 1)))]:
            entry = round(entry_px, 2)
            stop = compute_stop(entry, past.get("atr_14"), exits)
            shares = position_size(equity_now, float(risk.get("risk_per_trade_pct", 1.0)), entry, stop,
                                   float(risk.get("max_position_value_pct", 10.0)))
            value = shares * entry
            if shares <= 0 or (exposure + value) / equity_now * 100 > float(risk.get("max_total_exposure_pct", 100)):
                continue
            exposure += value
            buy({"symbol": sym, "stop": stop, "target": compute_target(entry, stop, exits), "shares": shares,
                 "atr": past.get("atr_14")}, day, entry)

    prev_day = None
    for i, day in enumerate(days):
        # Idle cash earns the vehicle's return since yesterday's close.
        if vehicle and prev_day is not None and cash > 0 and vehicle in frames:
            v = frames[vehicle]["close"]
            cash *= v.asof(day) / v.asof(prev_day)
        prev_day = day

        # Rules-based universe: each January, the pool's top N by trailing dollar volume.
        if uni_size and day.year != active_year:
            active = set(select_universe(frames, symbols, day, uni_size))
            active_year = day.year

        # Core SPY: buy on day one, rebalance at the first open of each month.
        if core_pct > 0 and (day.year, day.month) != last_core_month:
            spy_open = frames["SPY"].loc[day, "open"]
            equity_now = mark_to_market(day)
            target_shares = equity_now * core_pct / spy_open
            delta = target_shares - core_shares
            if delta > 0:
                delta = min(delta, max(0.0, cash) / spy_open)
            cash -= delta * spy_open + abs(delta * spy_open) * SLIPPAGE
            core_shares += delta
            last_core_month = (day.year, day.month)

        # Open: rule exits signalled at yesterday's close (live: exit monitor at 09:35).
        for sym, p in list(positions.items()):
            if p.exit_next and day in frames[sym].index:
                close(p, day, frames[sym].loc[day, "open"], p.exit_next)

        # Morning/day: fill yesterday evening's entry orders.
        for order in pending:
            sym = order["symbol"]
            df = frames[sym]
            if day not in df.index or sym in positions:
                continue
            bar = df.loc[day]
            if bar["low"] > order["limit"]:
                continue  # limit not reached: DAY order expires
            fill = min(bar["open"], order["limit"]) * (1 + SLIPPAGE)
            shares = order["shares"]
            cost = shares * fill + commission(shares)
            fund(cost, day, frames["SPY"].loc[day, "open"])
            if cost > cash:
                shares = int((cash - 1) / fill)
                if shares <= 0:
                    continue
                cost = shares * fill + commission(shares)
            cash -= cost
            # Stop/target keep the planned distances from the planned entry.
            n_atr = order.get("atr")
            positions[sym] = Position(
                sym, shares, fill, order["stop"], order["stop"], order["target"], day, bar["close"], cost,
                unit_shares=shares, n_atr=n_atr,
                next_add=(fill + step * n_atr) if (max_units > 1 and n_atr) else None,
            )
        pending = []

        if entry_mode == "intraday" and i > 0:
            enter_intraday(day, days[i - 1])

        # Intraday exits: stop / target.
        for sym, p in list(positions.items()):
            df = frames[sym]
            if day not in df.index:
                continue
            bar = df.loc[day]
            if bar["open"] <= p.stop:
                close(p, day, bar["open"], "stop (gap)")
            elif bar["low"] <= p.stop:
                close(p, day, p.stop, "stop")
            elif p.target is not None and bar["open"] >= p.target:
                close(p, day, bar["open"], "target (gap)")
            elif p.target is not None and bar["high"] >= p.target:
                close(p, day, p.target, "target")

        # Pyramiding: add a unit when price reaches next_add (a buy-stop order live).
        if max_units > 1:
            equity_now = mark_to_market(day)
            exposure_now = sum(q.shares * frames[q.symbol]["close"].asof(day) for q in positions.values())
            for sym, p in list(positions.items()):
                df = frames[sym]
                if (p.next_add is None or p.units >= max_units or day not in df.index
                        or p.exit_next or day == p.entry_date):
                    continue
                bar = df.loc[day]
                if bar["high"] < p.next_add:
                    continue
                fill = max(bar["open"], p.next_add) * (1 + SLIPPAGE)
                add = p.unit_shares
                cap = float(risk.get("max_total_exposure_pct", 100)) / 100 * equity_now
                if exposure_now + add * fill > cap or add * fill + commission(add) > cash:
                    p.next_add = None  # no room: stop pyramiding this position
                    continue
                cost = add * fill + commission(add)
                cash -= cost
                exposure_now += add * fill
                p.entry = (p.entry * p.shares + fill * add) / (p.shares + add)
                p.shares += add
                p.entry_cost += cost
                p.units += 1
                # Turtle rule: stop for all units moves to 2N below the latest add.
                p.stop = max(p.stop, round(fill - float(exits["stop_atr_mult"]) * p.n_atr, 2))
                p.next_add = fill + step * p.n_atr

        # Close: time exit and strategy exit (sold next open), trail stops.
        for sym, p in list(positions.items()):
            if day not in ind[sym].index:
                continue
            row = ind[sym].loc[day]
            close_px = row["current_price"]
            held = int(((frames[sym].index > p.entry_date) & (frames[sym].index <= day)).sum())
            if held >= int(exits["max_hold_days"]):
                p.exit_next = "time"
                continue
            reason = strat.exit_signal(row.to_dict(), p, params, exits)
            if reason:
                p.exit_next = reason.split(":")[0]
                continue
            p.highest_close = max(p.highest_close, close_px)
            atr = row["atr_14"] if pd.notna(row["atr_14"]) else None
            p.stop = trailing_stop(p.entry, p.initial_stop, p.stop, p.highest_close, atr, exits)

        equity = mark_to_market(day)
        equity_curve.append((day, equity))

        # Evening: new signals for tomorrow.
        if i == len(days) - 1 or entry_mode == "intraday":
            continue
        if params.get("market_filter", True):
            spy_row = ind["SPY"].loc[day].to_dict()
            if not market_regime_ok(spy_row)[0]:
                continue
        slots = int(risk.get("max_open_positions", 2)) - len(positions)
        if slots <= 0:
            continue
        exposure = sum(p.shares * frames[p.symbol]["close"].asof(day) for p in positions.values())
        spy_context = market_context(ind["SPY"].loc[day].to_dict())
        candidates = []
        for sym in symbols:
            if sym in positions or sym not in active or sym not in ind or day not in ind[sym].index:
                continue
            row = ind[sym].loc[day]
            indicators = {k: (None if pd.isna(v) else float(v)) for k, v in row.items()}
            indicators.update(spy_context)
            if not strat.signal(indicators, params)[0]:
                continue
            candidates.append((strat.score(indicators), sym, indicators))
        candidates.sort(reverse=True)
        for _, sym, indicators in candidates[: min(slots, int(risk.get("max_new_trades_per_day", 1)))]:
            entry = round(indicators["current_price"], 2)
            stop = compute_stop(entry, indicators.get("atr_14"), exits)
            target = compute_target(entry, stop, exits)
            shares = position_size(equity, float(risk.get("risk_per_trade_pct", 1.0)), entry, stop,
                                   float(risk.get("max_position_value_pct", 10.0)))
            value = shares * entry
            if shares <= 0 or (exposure + value) / equity * 100 > float(risk.get("max_total_exposure_pct", 100)):
                continue
            if blocked and blocked(sym, day):
                continue
            exposure += value
            order = {"symbol": sym, "limit": entry, "stop": stop, "target": target, "shares": shares,
                     "atr": indicators.get("atr_14")}
            if entry_mode == "same_close":
                buy(order, day, entry)
                equity_curve[-1] = (day, mark_to_market(day))
            else:
                pending.append(order)

    last_day = days[-1]
    for p in list(positions.values()):
        close(p, last_day, frames[p.symbol]["close"].asof(last_day), "end of test")
    if equity_curve:
        equity_curve[-1] = (last_day, cash + core_shares * frames["SPY"]["close"].asof(last_day))

    return summarize(equity_curve, trades, frames["SPY"], start, initial_equity, params, cfg)


def select_universe(frames: dict, pool: list[str], day, size: int, lookback: int = 63) -> list[str]:
    """Top `size` of `pool` by average dollar volume over the `lookback` days before `day`.

    Uses only data before `day`, so the choice could have been made at the time.
    """
    ranked = []
    for sym in pool:
        df = frames.get(sym)
        if df is None:
            continue
        past = df[df.index < day].tail(lookback)
        if len(past) < lookback:
            continue
        ranked.append(((past["close"] * past["volume"]).mean(), sym))
    ranked.sort(reverse=True)
    return [s for _, s in ranked[:size]]


def _metrics(curve: pd.Series) -> dict:
    years = max((curve.index[-1] - curve.index[0]).days / 365.25, 1e-9)
    total = curve.iloc[-1] / curve.iloc[0] - 1
    cagr = (curve.iloc[-1] / curve.iloc[0]) ** (1 / years) - 1
    rets = curve.pct_change().dropna()
    sharpe = (rets.mean() / rets.std() * math.sqrt(252)) if rets.std() > 0 else 0.0
    drawdown = (curve / curve.cummax() - 1).min()
    return {"total_return_pct": round(total * 100, 2), "cagr_pct": round(cagr * 100, 2),
            "max_drawdown_pct": round(drawdown * 100, 2), "sharpe": round(sharpe, 2)}


def summarize(equity_curve, trades, spy, start, initial, params, cfg) -> dict:
    curve = pd.Series({d: v for d, v in equity_curve}).sort_index()
    spy_curve = spy["close"][(spy.index >= curve.index[0]) & (spy.index <= curve.index[-1])]
    spy_curve = spy_curve / spy_curve.iloc[0] * initial
    pnl = np.array([t["pnl"] for t in trades]) if trades else np.array([])
    wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
    rs = [t["r"] for t in trades if t["r"] is not None]
    exposure_days = sum(t["days"] for t in trades)

    reasons: dict[str, int] = {}
    for t in trades:
        reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1

    return {
        "period": f"{curve.index[0].date()} to {curve.index[-1].date()}",
        "market_filter": bool(params.get("market_filter", True)),
        "start_equity": initial,
        "end_equity": round(curve.iloc[-1], 2),
        "strategy": _metrics(curve),
        "spy_buy_and_hold": _metrics(spy_curve),
        "trades": len(trades),
        "win_rate_pct": round(len(wins) / len(trades) * 100, 1) if trades else 0.0,
        "avg_win": round(wins.mean(), 2) if len(wins) else 0.0,
        "avg_loss": round(losses.mean(), 2) if len(losses) else 0.0,
        "profit_factor": round(wins.sum() / -losses.sum(), 2) if len(losses) and losses.sum() < 0 else None,
        "expectancy_usd": round(pnl.mean(), 2) if trades else 0.0,
        "avg_r": round(float(np.mean(rs)), 2) if rs else 0.0,
        "avg_days_held": round(exposure_days / len(trades), 1) if trades else 0.0,
        "exit_reasons": reasons,
        "trade_list": trades,
        "equity_curve": [(d.date().isoformat(), round(v, 2)) for d, v in curve.items()],
        "config": {"risk": cfg.get("risk"), "exits": exits_cfg(cfg), "params": params},
    }


def print_report(r: dict) -> None:
    s, b = r["strategy"], r["spy_buy_and_hold"]
    print(f"\nBACKTEST {r['period']}  (market filter {'on' if r['market_filter'] else 'off'})")
    print(f"{'':22}{'Strategy':>12}{'SPY hold':>12}")
    for key, label in [("total_return_pct", "Total return %"), ("cagr_pct", "Yearly (CAGR) %"),
                       ("max_drawdown_pct", "Max drawdown %"), ("sharpe", "Sharpe")]:
        print(f"{label:22}{s[key]:>12}{b[key]:>12}")
    print(f"\nEnd equity: {r['end_equity']:,.2f} (from {r['start_equity']:,.0f})")
    print(f"Trades: {r['trades']}  win rate {r['win_rate_pct']}%  avg R {r['avg_r']}  "
          f"profit factor {r['profit_factor']}")
    print(f"Avg win {r['avg_win']:,.2f}  avg loss {r['avg_loss']:,.2f}  "
          f"expectancy {r['expectancy_usd']:,.2f}/trade  avg hold {r['avg_days_held']} days")
    print(f"Exit reasons: {r['exit_reasons']}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Backtest the live strategy.")
    ap.add_argument("--start", default="2018-01-01")
    ap.add_argument("--end", default=None)
    ap.add_argument("--no-market-filter", action="store_true")
    ap.add_argument("--refresh", action="store_true", help="re-download price data")
    ap.add_argument("--equity", type=float, default=100_000.0)
    ap.add_argument("--entry-mode", choices=ENTRY_MODES, default="same_close",
                    help="same_close = one scan near the close (live default); next_day; intraday")
    args = ap.parse_args()

    result = run_backtest(load_config(), args.start, args.end,
                          market_filter=False if args.no_market_filter else None,
                          refresh=args.refresh, initial_equity=args.equity, entry_mode=args.entry_mode)
    print_report(result)

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    name = f"{args.start}_{args.end or 'today'}_{'mf' if result['market_filter'] else 'nomf'}.json"
    (RESULTS_DIR / name).write_text(json.dumps(result, indent=1, default=str), encoding="utf-8")
    pd.DataFrame(result["trade_list"]).to_csv(RESULTS_DIR / name.replace(".json", "_trades.csv"), index=False)
    print(f"\nSaved data/backtests/{name} (and _trades.csv)")


if __name__ == "__main__":
    main()
