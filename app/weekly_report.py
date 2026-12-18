"""Weekly check: did live trading do what the backtest would have done?

Every Friday after the close (and on /weekly): the backtest's rules are run on
this week's closing prices for the live watchlist, and the breakouts they find
are matched against the proposals the bot actually sent and what happened to
them. Differences show where live results will drift from the tests:

- Missed: the rules saw a breakout but no proposal was sent (already held or
  on order, limits full, scan skipped or the gateway was down).
- Not taken: a proposal was sent but never approved or never filled.
- Extra: a proposal for a breakout the closing prices don't confirm (the live
  price at 15:40 was above the level, the close wasn't).
"""
import logging
from datetime import date, datetime, timedelta

import pandas as pd

from .backtest import load_bars
from .data import indicator_frame
from .market_hours import NY, now_ny
from .proposal_store import load_registry, parse_datetime
from .strategies import get_strategy, market_context
from .trade_plan import market_regime_ok
from .universe import live_watchlist

logger = logging.getLogger(__name__)

FILLED = {"PAPER_ORDER_FILLED", "PAPER_FILLED", "POSITION_CLOSED"}  # bought (and maybe sold since)


def week_days(today: date) -> tuple[date, date]:
    monday = today - timedelta(days=today.weekday())
    return monday, monday + timedelta(days=4)


def rule_signals(cfg: dict, symbols: list[str], start: date, end: date, refresh: bool = True) -> set[tuple[date, str]]:
    """(day, symbol) for every close in [start, end] where the strategy's rules pass."""
    strat = get_strategy(cfg)
    params = dict(cfg.get("strategy", {}).get("params", {}))
    hist_start = (start - timedelta(days=30)).isoformat()
    spy = indicator_frame(load_bars("SPY", hist_start, None, refresh))
    found = set()
    for sym in symbols:
        try:
            ind = indicator_frame(load_bars(sym, hist_start, None, refresh))
        except Exception as exc:
            logger.warning("Weekly report: no data for %s (%s)", sym, exc)
            continue
        for ts, row in ind[(ind.index >= pd.Timestamp(start)) & (ind.index <= pd.Timestamp(end))].iterrows():
            if ts not in spy.index:
                continue
            spy_row = spy.loc[ts].to_dict()
            if params.get("market_filter", True) and not market_regime_ok(spy_row)[0]:
                continue
            values = {k: (None if pd.isna(v) else float(v)) for k, v in row.items()}
            values.update(market_context(spy_row))
            if strat.signal(values, params)[0]:
                found.add((ts.date(), sym))
    return found


def live_proposals(registry: dict, start: date, end: date) -> list[dict]:
    out = []
    for p in (registry.get("proposals") or {}).values():
        created = p.get("created_at_utc")
        if not created:
            continue
        day = parse_datetime(created).astimezone(NY).date()
        if start <= day <= end:
            out.append({**p, "_day": day})
    return out


def outcome(p: dict) -> str:
    if p.get("execution_status") in FILLED:
        return "bought"
    if p.get("execution_status") == "PAPER_ORDER_EXPIRED":
        return "approved, order expired unfilled"
    if p.get("status") == "APPROVED" or p.get("decision") == "APPROVED":
        return "approved, not filled"
    if p.get("status") == "REJECTED" or p.get("decision") == "REJECTED":
        return "rejected"
    if p.get("status") == "EXPIRED":
        return "no answer (expired)"
    return str(p.get("status") or "?").lower()


def held_symbols() -> set[str]:
    """Held or pending-buy symbols from the stats file (no gateway call)."""
    from .stats import read_stats

    stats = read_stats() or {}
    rows = (stats.get("positions") or []) + (stats.get("pending_buys") or [])
    return {str(r.get("symbol") or "").upper() for r in rows}


def build_report(signals: set[tuple[date, str]], proposals: list[dict], start: date, end: date,
                 held: set[str] | None = None) -> str:
    held = held or set()
    sent = {(p["_day"], str(p["symbol"]).upper()): p for p in proposals}
    matched = sorted(k for k in signals if k in sent)
    missed = sorted(k for k in signals if k not in sent and k[1] not in held)
    already = sorted(k for k in signals if k not in sent and k[1] in held)
    extra = sorted(k for k in sent if k not in signals)
    if already:
        lines_held = [f"- {k[0]:%a %d %b} {k[1]}" for k in already]
    else:
        lines_held = []
    bought = [k for k in matched if outcome(sent[k]) == "bought"]

    def line(k, note=""):
        return f"- {k[0]:%a %d %b} {k[1]}{note}"

    lines = [f"WEEKLY CHECK {start:%d %b} - {end:%d %b}: live vs backtest rules",
             f"Rule breakouts at the close: {len(signals)}. Proposals sent: {len(proposals)}. "
             f"Bought as the backtest would: {len(bought)}."]
    if matched:
        lines.append("\nMatched (rules and live agree):")
        lines += [line(k, f": {outcome(sent[k])}") for k in matched]
    if missed:
        lines.append("\nMissed (rules saw it, no proposal sent):")
        lines += [line(k) for k in missed]
        lines.append("Usually: already held or on order, position or daily limits full, or the scan didn't run.")
    if lines_held:
        lines.append("\nAlready held (no new trade needed, same as the backtest):")
        lines += lines_held
    if extra:
        lines.append("\nExtra (proposal sent, the close doesn't confirm it):")
        lines += [line(k, f": {outcome(sent[k])}") for k in extra]
    not_taken = [k for k in matched if outcome(sent[k]) != "bought"]
    if not signals and not proposals:
        lines.append("\nNo breakouts this week, and none proposed: live and backtest agree.")
    elif not missed and not extra and not not_taken:
        lines.append("\nLive trading matched the backtest this week.")
    elif not_taken:
        lines.append(f"\n{len(not_taken)} rule trade(s) not bought. The backtest takes every signal, so "
                     "skipped trades make live results differ from the tests.")
    return "\n".join(lines)


def weekly_report(cfg: dict, today: date | None = None) -> str:
    today = today or now_ny().date()
    start, end = week_days(today)
    end = min(end, today)
    signals = rule_signals(cfg, live_watchlist(cfg), start, end)
    return build_report(signals, live_proposals(load_registry(), start, end), start, end, held_symbols())
