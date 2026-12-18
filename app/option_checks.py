"""Checks for option trades, ready for when the bot starts trading options.

Pure functions: nothing here places orders. Nothing calls this yet for live
trading; `options.enabled` in config.yaml stays false until options are
paper-traded and wired into proposals.

Rules from "How to Trade Options" (Unusual Whales), pages 3, 17 and 18:
- Know the most a trade can lose before entering. If a short call has
  nothing bought behind it the loss has no limit, so refuse it.
- Size from that worst case: whole contracts under the risk budget, and if
  the answer is zero, don't round up.
- Check the bid-ask gap; crossing a wide one costs money on the way in and out.
- Enter multi-leg trades as one order at one limit price.

A leg is {"kind": "C" or "P", "strike": float, "qty": int, "price": float}:
qty > 0 bought, qty < 0 sold, price per share (bought at the ask, sold at
the bid). All legs share one expiration and one underlying.
"""
import math
from typing import Iterable, Optional

MULTIPLIER = 100

DEFAULTS = {
    "enabled": False,
    "defined_risk_only": True,
    "risk_per_trade_pct": 1.0,   # worst case per trade, % of equity
    "max_spread_pct": 5.0,       # bid-ask gap as % of the mid price
    "min_open_interest": 100,
    "min_days_to_expiry": 21,    # buyers: give the idea about twice the time it needs
    "close_at_days_left": 21,    # sellers: close with about three weeks left
}


def options_cfg(cfg: dict) -> dict:
    merged = dict(DEFAULTS)
    merged.update(cfg.get("options") or {})
    return merged


def _intrinsic(kind: str, strike: float, s: float) -> float:
    return max(s - strike, 0.0) if kind == "C" else max(strike - s, 0.0)


def net_premium(legs: Iterable[dict]) -> float:
    """Per contract: > 0 paid (debit), < 0 received (credit)."""
    return sum(int(l["qty"]) * float(l["price"]) for l in legs) * MULTIPLIER


def payoff_at_expiry(legs: list[dict], s: float) -> float:
    """Profit or loss per one set of legs if the underlying finishes at `s`."""
    value = sum(int(l["qty"]) * _intrinsic(l["kind"], float(l["strike"]), s) for l in legs)
    return value * MULTIPLIER - net_premium(legs)


def is_defined_risk(legs: list[dict]) -> bool:
    """Every option sold has one bought further out (net short calls or puts = undefined).

    A short put alone is "defined" in the strict sense (the stock can only go to
    zero), but it can lose almost the whole strike, so it counts as undefined here.
    """
    calls = sum(int(l["qty"]) for l in legs if l["kind"] == "C")
    puts = sum(int(l["qty"]) for l in legs if l["kind"] == "P")
    return calls >= 0 and puts >= 0


def max_loss(legs: list[dict]) -> Optional[float]:
    """Worst loss at expiry per set of legs (positive number), or None if unlimited.

    The payoff is straight between strikes, so the worst case is at 0, at a
    strike, or (with net short calls) unlimited above the top strike.
    """
    if not legs:
        return None
    if sum(int(l["qty"]) for l in legs if l["kind"] == "C") < 0:
        return None
    points = {0.0} | {float(l["strike"]) for l in legs}
    worst = min(payoff_at_expiry(legs, s) for s in points)
    return round(max(0.0, -worst), 2)


def max_profit(legs: list[dict]) -> Optional[float]:
    """Best profit at expiry per set, or None if unlimited (net long calls)."""
    if sum(int(l["qty"]) for l in legs if l["kind"] == "C") > 0:
        return None
    points = {0.0} | {float(l["strike"]) for l in legs}
    return round(max(payoff_at_expiry(legs, s) for s in points), 2)


def contracts_for_risk(equity: float, risk_pct: float, loss_per_set: Optional[float]) -> int:
    """Whole sets whose worst case fits under risk_pct of equity. Never rounds up."""
    if loss_per_set is None or loss_per_set <= 0 or equity <= 0:
        return 0
    return int(equity * risk_pct / 100.0 // loss_per_set)


def spread_pct(bid: float, ask: float) -> Optional[float]:
    """Bid-ask gap as % of the mid price."""
    if not (bid is not None and ask is not None and math.isfinite(bid) and math.isfinite(ask)):
        return None
    if bid < 0 or ask <= 0 or ask < bid:
        return None
    mid = (bid + ask) / 2.0
    return (ask - bid) / mid * 100.0 if mid > 0 else None


def check_option_trade(legs: list[dict], quotes: list[dict], equity: float,
                       days_to_expiry: int, cfg: dict) -> dict:
    """Every rule for one proposed option trade.

    quotes: one {"bid", "ask", "open_interest"} per leg, in the same order.
    Returns {"ok", "reasons" (why it was refused), "contracts", "max_loss_per_set",
    "max_loss_usd", "max_profit_per_set", "net_premium_per_set", "defined_risk"}.
    """
    o = options_cfg(cfg)
    reasons = []
    if len(quotes) != len(legs):
        reasons.append("a quote is missing for a leg")

    defined = is_defined_risk(legs)
    if o["defined_risk_only"] and not defined:
        reasons.append("an option is sold with nothing bought behind it (undefined risk)")

    loss = max_loss(legs)
    if loss is None:
        reasons.append("the most this trade can lose has no limit")

    for leg, q in zip(legs, quotes):
        name = f"{leg['strike']:g}{leg['kind']}"
        gap = spread_pct(q.get("bid"), q.get("ask"))
        if gap is None:
            reasons.append(f"{name}: no valid bid and ask")
        elif gap > float(o["max_spread_pct"]):
            reasons.append(f"{name}: bid-ask gap {gap:.1f}% of mid (limit {o['max_spread_pct']}%)")
        oi = q.get("open_interest")
        if oi is not None and oi < int(o["min_open_interest"]):
            reasons.append(f"{name}: open interest {oi} (minimum {o['min_open_interest']})")

    if days_to_expiry < int(o["min_days_to_expiry"]):
        reasons.append(f"{days_to_expiry} days to expiry (minimum {o['min_days_to_expiry']})")

    contracts = contracts_for_risk(equity, float(o["risk_per_trade_pct"]), loss)
    if loss is not None and contracts == 0:
        reasons.append(f"one contract can lose {loss:,.0f} USD, more than "
                       f"{o['risk_per_trade_pct']}% of the account: find a smaller version")

    return {
        "ok": not reasons,
        "reasons": reasons,
        "contracts": contracts if not reasons else 0,
        "defined_risk": defined,
        "max_loss_per_set": loss,
        "max_loss_usd": round(loss * contracts, 2) if loss is not None and not reasons else None,
        "max_profit_per_set": max_profit(legs),
        "net_premium_per_set": round(net_premium(legs), 2),
    }
