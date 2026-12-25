"""Core holding + T-bill cash sweep (the `portfolio` section of config.yaml).

- Core: keep `core_spy_pct` of equity in `core_symbol` (VOO, an S&P 500 fund;
  SPY in the backtest). Rebalanced on the first trading day of each month when
  it is more than `rebalance_band_pct` away from target. If that fails, it is
  tried again on each trading day through the 7th.
- Sweep: every trading day at 15:45 New York time (12:45 on half days), idle cash above a buffer
  goes into `cash_symbol` (BIL, 1-3 month T-bills); if cash runs short, BIL is sold.
- Before a Turtle entry, BIL is sold if needed to pay for it. With `core_min_pct`
  set, core shares are sold too, but never below that share of equity. The
  monthly rebalance then buys the core back with whatever cash is spare.
- Only US dollars really held are spent (see usd_cash.py): no purchase may borrow.

Core and T-bill holdings are excluded from the Turtle position count, its
exposure limit and the exit monitor.
"""
import json
import logging
import math
from pathlib import Path

from ib_insync import MarketOrder

from . import broker, usd_cash
from .symbols import from_ib
from .allocator_symbols import core_floor_pct, portfolio_cfg, portfolio_symbols  # noqa: F401 (re-exported)
from .execution import TRADING_LOCK, _ensure_event_loop
from .ib_client import IBClient
from .market_hours import is_market_open, now_ny
from .option_positions import is_option, locked_shares

logger = logging.getLogger(__name__)

REBALANCE_FILE = Path(__file__).resolve().parent.parent / "data" / "rebalance.json"
REJECTED = ("Cancelled", "ApiCancelled", "Inactive")


def rebalanced_this_month() -> bool:
    try:
        return json.loads(REBALANCE_FILE.read_text(encoding="utf-8")).get("month") == f"{now_ny():%Y-%m}"
    except (OSError, ValueError, AttributeError):
        return False  # unknown: check again; a holding already on target is left alone


def _mark_rebalanced() -> None:
    try:
        REBALANCE_FILE.parent.mkdir(parents=True, exist_ok=True)
        REBALANCE_FILE.write_text(json.dumps({"month": f"{now_ny():%Y-%m}"}), encoding="utf-8")
    except OSError:
        logger.exception("Could not record the rebalance")


def _client(cfg, ib) -> IBClient:
    b = cfg["broker"]
    c = IBClient(b["host"], b["port"], int(b["client_id"]))
    c.ib = ib  # reuse the open trading session for the USD conversion
    return c


def _held(ib, symbol: str) -> tuple[int, float]:
    """(shares, last price) for a symbol from the portfolio."""
    for it in ib.portfolio():
        if from_ib(it.contract.symbol) == symbol.upper() and not is_option(it.contract):
            return int(it.position), float(it.marketPrice)
    return 0, 0.0


def _price(ib, symbol: str) -> float:
    shares, px = _held(ib, symbol)
    if shares and px > 0:
        return px
    bars = ib.reqHistoricalData(broker.stock(ib, symbol), "", "5 D", "1 day", "TRADES", True)
    if not bars:
        raise RuntimeError(f"No price for {symbol}")
    return float(bars[-1].close)


def _account(cfg, ib) -> tuple[float, float, float]:
    """(equity USD, US dollars held, cost of open BUY orders USD)."""
    c = _client(cfg, ib)
    equity = c.get_account_value("NetLiquidation")
    cash = usd_cash.usd_balance(ib)
    ib.reqAllOpenOrders()
    reserved = usd_cash.open_buys_usd(ib.openTrades(), lambda sym: _price(ib, sym))
    if equity <= 0:
        raise RuntimeError("Account value unavailable.")
    return equity, cash, reserved


def _market(ib, symbol: str, action: str, qty: int) -> str:
    order = MarketOrder(action, qty)
    order.tif = "DAY"
    trade = ib.placeOrder(broker.stock(ib, symbol), order)
    ib.sleep(3)
    return trade.orderStatus.status


def raise_cash(ib, cfg: dict, needed_usd: float, use_core: bool = True) -> str | None:
    """Make sure `needed_usd` can be paid without borrowing, selling T-bill ETF if needed,
    then core shares down to `core_min_pct` (if set and `use_core`).

    Returns a note when something was sold. Raises InsufficientUSD, before selling
    anything, when the dollars are not there.
    """
    pf = portfolio_cfg(cfg)
    equity, cash, reserved = _account(cfg, ib)
    available = cash - reserved
    sym, held, px = pf["cash_symbol"], 0, 0.0
    if pf["idle_cash"] == "tbills":
        held, _ = _held(ib, sym)
        if held > 0:
            px = _price(ib, sym)
            selling = min(held, usd_cash.pending_sells(ib.openTrades(), sym))
            held -= selling
            available += selling * px
    plan = usd_cash.plan_funding(needed_usd, available, held, px)
    sales = [(sym, plan.sell_qty, px)]
    floor = core_floor_pct(pf) if use_core else None
    if not plan.ok and floor is not None:
        core, core_px = pf["core_symbol"], _price(ib, pf["core_symbol"])
        core_held, _ = _held(ib, core)
        selling = min(core_held, usd_cash.pending_sells(ib.openTrades(), core))
        core_held -= selling
        spare = max(0, int((core_held * core_px - equity * floor / 100) / core_px))
        spare = min(spare, max(0, core_held - locked_shares(ib, core)))  # keep shares behind sold calls
        core_plan = usd_cash.plan_funding(needed_usd, available + selling * core_px + held * px, spare, core_px)
        if not core_plan.ok:
            raise usd_cash.InsufficientUSD(f"{plan.reason} {core} may only be sold down to {floor:g}% of the account, and not the shares behind a sold call.")
        if core_plan.sell_qty and not is_market_open():
            raise usd_cash.InsufficientUSD(f"{plan.reason} {core} can only be sold while the market is open.")
        plan, sales = core_plan, [(sym, held, px), (core, core_plan.sell_qty, core_px)]
    if not plan.ok:
        raise usd_cash.InsufficientUSD(plan.reason)
    notes = []
    for symbol, qty, price in sales:
        if qty <= 0:
            continue
        status = _market(ib, symbol, "SELL", qty)
        if status in REJECTED:
            raise usd_cash.InsufficientUSD(f"Could not sell {symbol} to pay for the trade ({status}).")
        notes.append(f"Sold {qty} {symbol} (~{qty * price:,.0f} USD) to pay for the trade ({status}).")
    return "\n".join(notes) or None


def _affordable(ib, cfg: dict, px: float, cash: float) -> int:
    """Shares at `px` that `cash` plus T-bills can pay for."""
    pf = portfolio_cfg(cfg)
    if pf["idle_cash"] == "tbills":
        held, bill_px = _held(ib, pf["cash_symbol"])
        # raise_cash sells 1% more than needed, so leave that margin.
        cash += held * bill_px / usd_cash.SAFETY_FACTOR
    return max(0, int(cash / (px * usd_cash.SAFETY_FACTOR)))


def purchase_block_reason(cfg: dict, needed_usd: float, exclude: str | None = None) -> str | None:
    """Why a purchase must not go ahead, or None. Sells nothing (used by /stage)."""
    _ensure_event_loop()
    try:
        with TRADING_LOCK, broker.trading_session(cfg) as ib:
            cash = usd_cash.usd_balance(ib)
            ib.reqAllOpenOrders()
            reserved = usd_cash.open_buys_usd(ib.openTrades(), lambda sym: _price(ib, sym), exclude)
            plan = usd_cash.plan_funding(needed_usd, cash - reserved)
            return None if plan.ok else plan.reason
    except Exception as exc:
        logger.exception("USD cash check failed")
        return f"USD cash check failed: {type(exc).__name__}: {exc}"


def sweep_cash(cfg: dict, notify=lambda t: None) -> str:
    """Invest idle cash in T-bills, or sell T-bills if cash is short."""
    _ensure_event_loop()
    pf = portfolio_cfg(cfg)
    if pf["idle_cash"] != "tbills":
        return "Cash sweep off."
    sym = pf["cash_symbol"]
    with TRADING_LOCK, broker.trading_session(cfg) as ib:
        equity, cash, reserved = _account(cfg, ib)
        buffer = equity * float(pf["cash_buffer_pct"]) / 100
        px = _price(ib, sym)
        held, _ = _held(ib, sym)
        selling = min(held, usd_cash.pending_sells(ib.openTrades(), sym))
        held -= selling
        excess = cash + selling * px - reserved - buffer
        if excess > px * 10:
            qty = int(excess / px)
            status = _market(ib, sym, "BUY", qty)
            msg = f"CASH SWEEP: bought {qty} {sym} (~{qty * px:,.0f} USD) with idle cash ({status})."
        elif excess < -buffer / 2 and held > 0:
            qty = min(held, math.ceil(-excess / px))
            status = _market(ib, sym, "SELL", qty)
            msg = f"CASH SWEEP: sold {qty} {sym} (~{qty * px:,.0f} USD) to restore the cash buffer ({status})."
        else:
            return f"Cash sweep: nothing to do (idle cash {excess:,.0f} USD above buffer)."
    notify(msg)
    return msg


def rebalance_core(cfg: dict, notify=lambda t: None, force: bool = False) -> str:
    """Bring the core holding back to its target share of equity."""
    _ensure_event_loop()
    pf = portfolio_cfg(cfg)
    pct = float(pf["core_spy_pct"]) / 100
    if pct <= 0:
        return "Core holding off."
    sym = pf["core_symbol"]
    with TRADING_LOCK, broker.trading_session(cfg) as ib:
        equity, cash, reserved = _account(cfg, ib)
        px = _price(ib, sym)
        held, _ = _held(ib, sym)
        current, target = held * px, equity * pct
        diff = target - current
        band = equity * float(pf["rebalance_band_pct"]) / 100
        if abs(diff) < band and not force:
            _mark_rebalanced()
            return (f"Core {sym}: {current:,.0f} USD ({current / equity * 100:.1f}%), "
                    f"target {pct * 100:.0f}%: within band, no trade.")
        qty = int(abs(diff) / px)
        if qty <= 0:
            _mark_rebalanced()
            return f"Core {sym}: difference smaller than one share."
        notes = []
        if diff < 0:
            free = max(0, held - locked_shares(ib, sym))
            if free < qty:
                notes.append(f"{held - free} {sym} stay behind sold calls.")
                qty = free
            if qty <= 0:
                _mark_rebalanced()
                return f"Core {sym}: {current / equity * 100:.1f}%, above target, but every share is behind a sold call."
        if diff > 0 and core_floor_pct(pf) is not None:
            # Part of the core may be paying for trades: buy back only what spare cash allows.
            can = _affordable(ib, cfg, px, cash - reserved)
            if can < qty:
                notes.append(f"Spare cash covers {can} of the {qty} shares needed to reach the target.")
                qty = can
            if qty <= 0:
                _mark_rebalanced()
                return f"Core {sym}: {current / equity * 100:.1f}%, below target, but no spare cash to buy more."
        if diff > 0:
            try:
                note = raise_cash(ib, cfg, qty * px, use_core=False)
            except usd_cash.InsufficientUSD as exc:
                msg = f"CORE REBALANCE SKIPPED: {qty} {sym} not bought.\n{exc}"
                notify(msg)
                return msg
            if note:
                notes.append(note)
        status = _market(ib, sym, "BUY" if diff > 0 else "SELL", qty)
    if status in REJECTED:
        msg = f"CORE REBALANCE FAILED: the order for {qty} {sym} was not accepted ({status})."
        notify(msg)
        return msg
    _mark_rebalanced()
    msg = (f"CORE REBALANCE: {'bought' if diff > 0 else 'sold'} {qty} {sym} (~{qty * px:,.0f} USD) "
           f"to move from {current / equity * 100:.1f}% to "
           f"{(current + (qty if diff > 0 else -qty) * px) / equity * 100:.0f}% of the account ({status}).")
    if notes:
        msg += "\n" + "\n".join(notes)
    notify(msg)
    return msg
