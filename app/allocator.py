"""Core holding + T-bill cash sweep (the `portfolio` section of config.yaml).

- Core: keep `core_spy_pct` of equity in `core_symbol` (VOO, an S&P 500 fund;
  SPY in the backtest). Rebalanced on the first trading day of each month when
  it is more than `rebalance_band_pct` away from target.
- Sweep: every trading day at 15:45 New York time, idle cash above a buffer
  goes into `cash_symbol` (BIL, 1-3 month T-bills); if cash runs short, BIL is sold.
- Before a Turtle entry, BIL is sold if needed to pay for it.

Core and T-bill holdings are excluded from the Turtle position count, its
exposure limit and the exit monitor.
"""
import logging
import math

from ib_insync import MarketOrder

from . import broker
from .allocator_symbols import portfolio_cfg, portfolio_symbols  # noqa: F401 (re-exported)
from .execution import TRADING_LOCK, _ensure_event_loop
from .ib_client import IBClient

logger = logging.getLogger(__name__)


def _client(cfg, ib) -> IBClient:
    b = cfg["broker"]
    c = IBClient(b["host"], b["port"], int(b["client_id"]))
    c.ib = ib  # reuse the open trading session for the USD conversion
    return c


def _held(ib, symbol: str) -> tuple[int, float]:
    """(shares, last price) for a symbol from the portfolio."""
    for it in ib.portfolio():
        if it.contract.symbol.upper() == symbol.upper():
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
    """(equity USD, free cash USD, value of open non-sweep BUY orders USD)."""
    c = _client(cfg, ib)
    equity = c.get_account_value("NetLiquidation")
    cash = c.get_account_value("TotalCashValue")
    sweep = portfolio_cfg(cfg)["cash_symbol"].upper()
    reserved = sum(
        t.order.totalQuantity * (t.order.lmtPrice or 0)
        for t in ib.openTrades()
        if t.order.action == "BUY" and t.contract.symbol.upper() != sweep
        and t.orderStatus.status not in ("Cancelled", "Filled", "Inactive")
    )
    if equity <= 0:
        raise RuntimeError("Account value unavailable.")
    return equity, cash, reserved


def _market(ib, symbol: str, action: str, qty: int) -> str:
    order = MarketOrder(action, qty)
    order.tif = "DAY"
    trade = ib.placeOrder(broker.stock(ib, symbol), order)
    ib.sleep(3)
    return trade.orderStatus.status


def raise_cash(ib, cfg: dict, needed_usd: float) -> str | None:
    """Sell enough T-bill ETF to pay for `needed_usd` of new purchases. Returns a note or None."""
    pf = portfolio_cfg(cfg)
    if pf["idle_cash"] != "tbills":
        return None
    equity, cash, reserved = _account(cfg, ib)
    shortfall = needed_usd + reserved - cash
    if shortfall <= 0:
        return None
    sym = pf["cash_symbol"]
    held, _ = _held(ib, sym)
    if held <= 0:
        return None
    px = _price(ib, sym)
    qty = min(held, math.ceil(shortfall * 1.01 / px))
    status = _market(ib, sym, "SELL", qty)
    return f"Sold {qty} {sym} (~{qty * px:,.0f} USD) to pay for the trade ({status})."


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
        excess = cash - reserved - buffer
        px = _price(ib, sym)
        held, _ = _held(ib, sym)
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
            return (f"Core {sym}: {current:,.0f} USD ({current / equity * 100:.1f}%), "
                    f"target {pct * 100:.0f}%: within band, no trade.")
        qty = int(abs(diff) / px)
        if qty <= 0:
            return f"Core {sym}: difference smaller than one share."
        notes = []
        if diff > 0:
            note = raise_cash(ib, cfg, qty * px)
            if note:
                notes.append(note)
        status = _market(ib, sym, "BUY" if diff > 0 else "SELL", qty)
    msg = (f"CORE REBALANCE: {'bought' if diff > 0 else 'sold'} {qty} {sym} (~{qty * px:,.0f} USD) "
           f"to move from {current / equity * 100:.1f}% to {pct * 100:.0f}% of the account ({status}).")
    if notes:
        msg += "\n" + "\n".join(notes)
    notify(msg)
    return msg
