"""Sell monthly covered calls on the core holding (the `covered_calls` section of config.yaml).

Every trading day at 10:30 New York time, on paper accounts only:
- For each 100 core shares not already behind a call, sell one call about a month
  out whose delta is closest to `delta` (0.10 = roughly a 10% chance of finishing
  above the strike). Limit order at the middle of bid and ask, good for the day;
  if it doesn't fill, the next day tries again at the new price.
- On expiry day (10:30 and 15:00; 12:00 on half days) a call that is above or
  within 1% of its strike is bought back, so the shares are normally kept.
  Otherwise it is left to expire.

The bot never sells the shares behind an open call (see option_positions.locked_shares).
Delta is worked out from the option's own quoted price; without a usable quote nothing is sold.
"""
import logging
import math

from ib_insync import LimitOrder, Option

from . import broker
from .allocator import REJECTED, _account, _held, _price
from .allocator_symbols import portfolio_cfg
from .execution import TRADING_LOCK, _ensure_event_loop
from .market_hours import is_market_open, now_ny
from .option_positions import expiry_date, label, locked_shares, multiplier, short_calls, working_call_orders
from .usd_cash import pending_sells

logger = logging.getLogger(__name__)

DEFAULTS = {
    "enabled": False,
    "delta": 0.10,
    "target_days": 30,       # days to expiry aimed for ...
    "min_days": 20,          # ... and the range accepted
    "max_days": 45,
    "min_price": 0.20,       # don't sell a call for less than this per share (20 USD per contract)
    "max_spread_pct": 40.0,  # skip strikes whose bid/ask gap is wider than this % of the middle price
}
RATE = 0.04              # interest rate for the option formula; barely matters at one month
MAX_STRIKES = 14
NEAR_STRIKE = 0.99       # buy back on expiry day from 1% below the strike


def calls_cfg(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("covered_calls") or {})}


def _cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _call(spot: float, strike: float, years: float, vol: float) -> tuple[float, float]:
    """(Black-Scholes price, delta)."""
    sd = vol * math.sqrt(years)
    d1 = (math.log(spot / strike) + (RATE + vol * vol / 2) * years) / sd
    return spot * _cdf(d1) - strike * math.exp(-RATE * years) * _cdf(d1 - sd), _cdf(d1)


def implied_delta(price: float, spot: float, strike: float, years: float) -> float | None:
    """Delta at the volatility that explains `price`; None when no sensible volatility does."""
    low, high = 0.01, 3.0
    if not _call(spot, strike, years, low)[0] < price < _call(spot, strike, years, high)[0]:
        return None
    for _ in range(60):
        mid = (low + high) / 2
        low, high = (mid, high) if _call(spot, strike, years, mid)[0] < price else (low, mid)
    return _call(spot, strike, years, high)[1]


def to_tick(price: float, up: bool = False) -> float:
    """Valid option price: steps of 0.05 below 3 USD, 0.10 from there."""
    tick = 5 if price < 3 else 10  # cents
    steps = round(price * 100, 6) / tick
    return round((math.ceil(steps) if up else math.floor(steps)) * tick / 100, 2)


def pick_expiry(expirations, today, c: dict) -> str | None:
    from datetime import datetime

    days = {e: (datetime.strptime(e, "%Y%m%d").date() - today).days for e in expirations}
    ok = [e for e, d in days.items() if int(c["min_days"]) <= d <= int(c["max_days"])]
    return min(ok, key=lambda e: abs(days[e] - int(c["target_days"])), default=None)


def pick_strikes(strikes, spot: float) -> list[float]:
    """At most MAX_STRIKES, spread evenly over 1-12% above the price."""
    near = sorted(k for k in strikes if spot * 1.01 <= k <= spot * 1.12)
    step = max(1, math.ceil(len(near) / MAX_STRIKES))
    return near[::step]


def _quote(ticker) -> tuple[float, float] | None:
    bid, ask = ticker.bid, ticker.ask
    ok = all(x is not None and math.isfinite(x) and x > 0 for x in (bid, ask)) and ask >= bid
    return (float(bid), float(ask)) if ok else None


def choose_call(tickers, spot: float, today, c: dict):
    """(ticker, middle price, delta) closest to the wanted delta, or None."""
    want, best = float(c["delta"]), None
    for t in tickers:
        quote = _quote(t)
        if not quote:
            continue
        mid = sum(quote) / 2
        if (quote[1] - quote[0]) / mid * 100 > float(c["max_spread_pct"]) or to_tick(mid) < float(c["min_price"]):
            continue
        years = max((expiry_date(t.contract) - today).days, 1) / 365
        delta = implied_delta(mid, spot, t.contract.strike, years)
        if delta is None or not want * 0.5 <= delta <= want * 1.6:
            continue
        if best is None or abs(delta - want) < abs(best[2] - want):
            best = (t, mid, delta)
    return best


def _tickers(ib, contracts) -> list:
    ib.reqMarketDataType(3)  # real-time where subscribed, else 15 minutes delayed
    return ib.reqTickers(*contracts)


def _place(ib, contract, action: str, qty: int, price: float) -> str:
    trade = ib.placeOrder(contract, LimitOrder(action, qty, price, tif="DAY"))
    ib.sleep(3)
    return trade.orderStatus.status


def _close_expiring(ib, cfg: dict, sym: str, spot: float, today) -> list[str]:
    """Buy back calls that expire today and would (or might) take the shares away."""
    messages = []
    for p in short_calls(ib, sym):
        c = p.contract
        if expiry_date(c) != today or spot < c.strike * NEAR_STRIKE:
            continue
        if any(t.contract.conId == c.conId for t in working_call_orders(ib, sym, "BUY")):
            continue
        qty, warn = int(-p.position), f"{int(-p.position) * multiplier(c)} {sym} shares may be sold at {c.strike:g} tonight."
        c.exchange = "SMART"  # positions come without an exchange
        quote = _quote(_tickers(ib, [c])[0])
        if not quote:
            messages.append(f"COVERED CALL: no price to buy back {label(c)}, which expires today. {warn}")
            continue
        price = to_tick(quote[1], up=True)
        cost = price * qty * multiplier(c)
        _, cash, reserved = _account(cfg, ib)
        if cost > cash - reserved:
            messages.append(f"COVERED CALL: not enough US dollars ({cost:,.0f}) to buy back {label(c)}. {warn}")
            continue
        status = _place(ib, c, "BUY", qty, price)
        messages.append(
            f"COVERED CALL: could not buy back {label(c)} ({status}). {warn}" if status in REJECTED else
            f"COVERED CALL: buying back {qty} {label(c)} at up to {price:.2f} (~{cost:,.0f} USD) "
            f"to keep the shares; it expires today ({status}).")
    return messages


def _sell_new(ib, sym: str, spot: float, today, c: dict) -> str:
    shares, _ = _held(ib, sym)
    free = shares - pending_sells(ib.openTrades(), sym) - locked_shares(ib, sym)
    qty = free // 100
    if qty <= 0:
        return f"Covered calls: nothing to sell ({shares} {sym}, {locked_shares(ib, sym)} behind open calls)."
    stock = broker.stock(ib, sym)
    chains = [x for x in ib.reqSecDefOptParams(stock.symbol, "", stock.secType, stock.conId)
              if x.exchange == "SMART" and x.tradingClass == stock.symbol and str(x.multiplier) == "100"]
    expiry = pick_expiry(chains[0].expirations, today, c) if chains else None
    if not expiry:
        return f"COVERED CALL not sold: IBKR lists no {sym} expiry {c['min_days']}-{c['max_days']} days away."
    wanted = [Option(stock.symbol, expiry, k, "C", "SMART", currency="USD", tradingClass=stock.symbol)
              for k in pick_strikes(chains[0].strikes, spot)]
    contracts = [x for x in ib.qualifyContracts(*wanted) if x.conId] if wanted else []
    best = choose_call(_tickers(ib, contracts), spot, today, c) if contracts else None
    if not best:
        return (f"COVERED CALL not sold: no {sym} call with a usable price near delta {float(c['delta']):.2f}. "
                "Trying again next trading day.")
    ticker, mid, delta = best
    price = to_tick(mid)
    status = _place(ib, ticker.contract, "SELL", qty, price)
    if status in REJECTED:
        return (f"COVERED CALL FAILED: IBKR did not accept {label(ticker.contract)} ({status}). "
                "Check that the account has options permission.")
    return (f"COVERED CALL: selling {qty} {label(ticker.contract)} at {price:.2f} or better "
            f"(~{price * 100 * qty:,.0f} USD, delta {delta:.2f}, {sym} at {spot:.2f}) ({status}).\n"
            f"{qty * 100} {sym} shares are kept behind it until it expires.")


def manage_calls(cfg: dict, notify=lambda t: None, sell: bool = True) -> str:
    """Buy back expiring calls that need it, then (if `sell`) sell new ones."""
    c, pf = calls_cfg(cfg), portfolio_cfg(cfg)
    if not c["enabled"] or float(pf["core_spy_pct"]) <= 0:
        return "Covered calls off."
    if not is_market_open():
        return "Covered calls: the market is closed."
    _ensure_event_loop()
    sym, today = pf["core_symbol"].upper(), now_ny().date()
    with TRADING_LOCK, broker.trading_session(cfg) as ib:
        ib.reqAllOpenOrders()
        ib.sleep(1)
        shares, _ = _held(ib, sym)
        calls = short_calls(ib, sym)
        if shares < 100 and not calls:
            return f"Covered calls: {shares} {sym} held, 100 needed."
        spot = _price(ib, sym)
        messages = _close_expiring(ib, cfg, sym, spot, today)
        if locked_shares(ib, sym) > shares:
            messages.append(f"WARNING: sold calls need {locked_shares(ib, sym)} {sym} but only {shares} are held. "
                            "The loss on uncovered calls has no limit: buy them back in IBKR.")
        result = _sell_new(ib, sym, spot, today, c) if sell else ""
    if result.startswith("COVERED CALL"):
        messages.append(result)
    for m in messages:
        logger.info(m.replace("\n", " | "))
        notify(m)
    return "\n".join(messages) or result or "Covered calls: nothing to do."
