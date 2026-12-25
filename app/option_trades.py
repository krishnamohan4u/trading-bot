"""Buy calls on breakouts (the `options` section of config.yaml). Paper accounts only.

- Scan (15:46 New York time, 12:46 on half days): the same breakout signals as the
  stock strategy. For each, find a call about three months out with a delta near
  `delta`, and offer it in Telegram. Nothing is bought without a tap, even when
  automation.auto_execute is on.
- Size: whole contracts whose full cost fits in `premium_pct` of the account. The
  cost is the most a trade can lose. If one contract costs more, it is not offered.
- Exits, checked every few minutes: the stock closes below its prior 20-day low, the
  option has lost `stop_loss_pct` of its cost, or `exit_days` are left to expiry.
  These run even with the kill switch on or `enabled: false`: they only close risk.
  There is no stop order at IBKR for options, so exits need the bot to be running.

A symbol is traded one way at a time: never shares and a call together.
Records are in data/option_trades.json.
"""
import json
import logging
import math
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ib_insync import LimitOrder, Option

from . import broker, safety
from .allocator import REJECTED, _client, raise_cash
from .covered_calls import _quote, _tickers, implied_delta, pick_expiry, to_tick
from .execution import TRADING_LOCK, _ensure_event_loop
from .market_hours import NY, is_market_open, now_ny
from .option_positions import expiry_date, is_option, label
from .proposal_store import atomic_write_json, parse_datetime
from .symbols import from_ib
from .usd_cash import CashUnavailable, InsufficientUSD

logger = logging.getLogger(__name__)

FILE = Path(__file__).resolve().parent.parent / "data" / "option_trades.json"
REF = "optcall:"  # marks the bot's option orders at IBKR
ACTIVE = {"ORDERED", "OPEN", "CLOSING"}
_FILE_LOCK = threading.RLock()

DEFAULTS = {
    "enabled": False,
    "premium_pct": 1.0,       # most to pay (and to lose) per trade, % of the account
    "max_positions": 5,
    "max_new_per_day": 2,
    "delta": 0.60,
    "target_days": 91,        # calendar days to expiry aimed for ...
    "min_days": 60,           # ... and the range accepted
    "max_days": 140,
    "max_spread_pct": 10.0,   # bid/ask gap, % of the middle price
    "stop_loss_pct": 50.0,
    "exit_days": 21,          # sell when this many calendar days are left
}


def options_cfg(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("options") or {})}


# --- records -----------------------------------------------------------------

def load() -> dict:
    """{id: record}. A damaged file raises: never trade on a guess about what is held."""
    with _FILE_LOCK:
        return json.loads(FILE.read_text(encoding="utf-8")) if FILE.exists() else {}


def _update(trade_id: str, **fields) -> dict:
    with _FILE_LOCK:
        records = load()
        records[trade_id] = {**records.get(trade_id, {}), **fields}
        atomic_write_json(FILE, records)
        return records[trade_id]


def _claim(trade_id: str, status: str) -> tuple[dict | None, str]:
    """Move a waiting offer to `status` exactly once. Returns (record, problem)."""
    with _FILE_LOCK:
        rec = load().get(trade_id)
        if not rec:
            return None, "Option offer not found."
        if rec["status"] != "PENDING":
            return None, f"Already {rec['status']}."
        if parse_datetime(rec["expires_at"]) <= datetime.now(timezone.utc):
            _update(trade_id, status="EXPIRED")
            return None, "This offer expired. Nothing was bought."
        return _update(trade_id, status=status), ""


def active_symbols() -> set:
    return {r["symbol"] for r in load().values() if r["status"] in ACTIVE}


def _stamp() -> str:
    return now_ny().astimezone(timezone.utc).isoformat()


def _today(rec: dict, field: str) -> bool:
    return bool(rec.get(field)) and parse_datetime(rec[field]).astimezone(NY).date() == now_ny().date()


# --- finding a call ----------------------------------------------------------

def contracts_for(equity: float, premium_pct: float, ask: float) -> int:
    """Whole contracts whose full cost fits the budget. Never rounds up."""
    return int(equity * premium_pct / 100 // (ask * 100)) if equity > 0 and ask > 0 else 0


def find_call(ib, symbol: str, spot: float, c: dict, today=None) -> tuple[dict | None, str]:
    """({contract, ask, mid, delta}, "") or (None, why not)."""
    today = today or now_ny().date()
    stock = broker.stock(ib, symbol)
    chains = [x for x in ib.reqSecDefOptParams(stock.symbol, "", stock.secType, stock.conId)
              if x.exchange == "SMART" and x.tradingClass == stock.symbol.replace(" ", "")
              and str(x.multiplier) == "100"]
    expiry = pick_expiry(chains[0].expirations, today, c) if chains else None
    if not expiry:
        return None, f"no expiry {c['min_days']}-{c['max_days']} days away"
    near = sorted((k for k in chains[0].strikes if spot * 0.80 <= k <= spot * 1.05), key=lambda k: abs(k - spot * 0.96))
    wanted = [Option(stock.symbol, expiry, k, "C", "SMART", currency="USD", tradingClass=chains[0].tradingClass)
              for k in sorted(near[:16])]
    contracts = [x for x in ib.qualifyContracts(*wanted) if x.conId] if wanted else []
    best, want = None, float(c["delta"])
    for t in _tickers(ib, contracts) if contracts else []:
        quote = _quote(t)
        if not quote:
            continue
        mid = sum(quote) / 2
        if (quote[1] - quote[0]) / mid * 100 > float(c["max_spread_pct"]):
            continue
        years = max((expiry_date(t.contract) - today).days, 1) / 365
        delta = implied_delta(mid, spot, t.contract.strike, years)
        if delta is None or abs(delta - want) > 0.12:
            continue
        if best is None or abs(delta - want) < abs(best["delta"] - want):
            best = {"contract": t.contract, "ask": to_tick(quote[1], up=True), "mid": mid, "delta": delta}
    return (best, "") if best else (None, f"no call near delta {want:.2f} with a usable price")


def offer_text(rec: dict) -> str:
    cost = rec["qty"] * rec["ask"] * 100
    even = rec["strike"] + rec["ask"]
    return (f"OPTION IDEA: buy {rec['qty']} {rec['label']}\n"
            f"{rec['symbol']} broke out at {rec['spot']:.2f}.\n\n"
            f"Pay up to {rec['ask']:.2f} per share = {cost:,.0f} USD\n"
            f"Most you can lose: {cost:,.0f} USD ({cost / rec['equity'] * 100:.1f}% of the account)\n"
            f"Break-even at expiry: {even:.2f} ({(even / rec['spot'] - 1) * 100:+.1f}%)\n"
            f"Delta {rec['delta']:.2f}\n\n"
            "Buys the call instead of shares: approve this or the stock proposal, not both.")


def scan_options(cfg: dict, notify) -> str:
    """Offer calls on today's breakouts. notify(text, buttons)."""
    c = options_cfg(cfg)
    if not c["enabled"]:
        return "Option trades off."
    if safety.stop_file_present() or cfg.get("execution_mode") == "STOP":
        return "Option scan skipped: trading is stopped."
    if not is_market_open():
        return "Option scan skipped: the market is closed."
    from .ib_client import IBClient
    from .proposals_runner import SCAN_LOCK, scan

    _ensure_event_loop()
    records = load().values()
    slots = min(int(c["max_positions"]) - len(active_symbols()),
                int(c["max_new_per_day"]) - sum(_today(r, "ordered_at") for r in records))
    if slots <= 0:
        return "Option scan: no free slot."
    offers, notes = [], []
    with SCAN_LOCK:
        b = cfg["broker"]
        client = IBClient(b["host"], b["port"], int(b["client_id"]))
        try:
            client.connect()
            equity = client.get_account_value("NetLiquidation")
            if equity <= 0:
                raise RuntimeError("Account value unavailable.")
            skip = client.occupied_symbols() | {r["symbol"] for r in records if _today(r, "created_at")}
            signals, _ = scan(cfg, client, equity, skip)
            for s in signals:
                if len(offers) >= slots:
                    break
                sym, spot = s["symbol"], float(s["entry_price"])
                try:
                    found, why = find_call(client.ib, sym, spot, c)
                except Exception as exc:
                    logger.exception("Option search failed for %s", sym)
                    found, why = None, f"{type(exc).__name__}: {exc}"
                if found:
                    qty = contracts_for(equity, float(c["premium_pct"]), found["ask"])
                    if qty <= 0:
                        why = (f"one contract costs {found['ask'] * 100:,.0f} USD, "
                               f"over the {equity * float(c['premium_pct']) / 100:,.0f} USD limit")
                if why:
                    notes.append(f"{sym}: {why}")
                    continue
                con, now, trade_id = found["contract"], datetime.now(timezone.utc), uuid.uuid4().hex
                offers.append(_update(trade_id, **{
                    "id": trade_id, "symbol": sym, "label": label(con), "con_id": con.conId, "strike": con.strike,
                    "expiry": con.lastTradeDateOrContractMonth[:8], "qty": qty, "ask": found["ask"],
                    "delta": round(found["delta"], 2), "spot": spot, "equity": round(equity, 2), "status": "PENDING",
                    "created_at": _stamp(),
                    "expires_at": (now + timedelta(minutes=int(cfg.get("proposal_expiry_minutes", 30)))).isoformat()}))
        finally:
            client.disconnect()
    for rec in offers:
        notify(offer_text(rec), buttons(rec["id"], rec["symbol"]))
    if notes:
        logger.info("No option offered for %s", "; ".join(notes))
    return f"Option scan: {len(offers)} offered." + ("\nNot offered:\n- " + "\n- ".join(notes) if notes else "")


def buttons(trade_id: str, symbol: str) -> dict:
    return {"inline_keyboard": [[{"text": f"BUY {symbol} CALL", "callback_data": f"OA:{trade_id}"},
                                 {"text": "SKIP", "callback_data": f"OR:{trade_id}"}]]}


# --- buying ------------------------------------------------------------------

def _held(ib, con_id: int) -> tuple[int, float]:
    """(contracts held, average price per share) for one option."""
    for p in ib.positions():
        if is_option(p.contract) and p.contract.conId == con_id and p.position > 0:
            return int(p.position), float(p.avgCost) / 100
    return 0, 0.0


def _working(ib, con_id: int, action: str) -> list:
    return [t for t in ib.openTrades() if t.contract.conId == con_id and t.order.action == action
            and t.orderStatus.status not in (*REJECTED, "Filled")]


def _contract(ib, rec: dict):
    found = ib.qualifyContracts(Option(conId=rec["con_id"], exchange="SMART"))
    if not found or not found[0].conId:
        raise RuntimeError(f"IBKR no longer knows {rec['label']}.")
    found[0].exchange = "SMART"
    return found[0]


def _refusal(ib, cfg: dict, rec: dict) -> str | None:
    """Why this trade must not be placed now, or None. Missing account data refuses."""
    c, risk = options_cfg(cfg), cfg.get("risk", {})
    records = load().values()
    open_now = {r["con_id"] for r in records if r["status"] in ACTIVE} - {rec["con_id"]}
    if len(open_now) >= int(c["max_positions"]):
        return f"{len(open_now)} option trades are already open (limit {c['max_positions']})."
    placed = sum(_today(r, "ordered_at") for r in records)
    if placed >= int(c["max_new_per_day"]):
        return f"{placed} option trades placed today (limit {c['max_new_per_day']})."
    ib.reqAllOpenOrders()
    ib.sleep(1)
    busy = {from_ib(p.contract.symbol) for p in ib.positions() if p.position}
    busy |= {from_ib(t.contract.symbol) for t in ib.openTrades()}
    if rec["symbol"] in busy:
        return f"There is already a position or order in {rec['symbol']}."
    client = _client(cfg, ib)
    equity, pnl = client.get_account_value("NetLiquidation"), client.get_daily_pnl()
    if equity <= 0 or pnl is None:
        return "Account value or today's P&L is unavailable."
    if safety.daily_loss_pct(equity, pnl) >= float(risk["daily_loss_breaker_pct"]):
        return "Today's loss limit has been reached."
    cost = rec["qty"] * rec["ask"] * 100
    if cost > equity * float(c["premium_pct"]) / 100 * 1.02:
        return f"The cost ({cost:,.0f} USD) is over {c['premium_pct']}% of the account."
    return None


def approve(trade_id: str, cfg: dict) -> str:
    """Buy an offered call: limit order at the offered price, good for the day."""
    if not options_cfg(cfg)["enabled"]:
        return "NOT PLACED: option trades are switched off."
    if safety.stop_file_present() or cfg.get("execution_mode") in ("STOP", "RESEARCH_ONLY", "DRY_RUN"):
        return "NOT PLACED: trading is stopped."
    if not is_market_open():
        return "NOT PLACED: the market is closed."
    rec, problem = _claim(trade_id, "CHECKING")
    if not rec:
        return problem
    _ensure_event_loop()
    sent = False
    try:
        with TRADING_LOCK, broker.trading_session(cfg) as ib:
            contract = _contract(ib, rec)
            reason = _refusal(ib, cfg, rec)
            if not reason:
                quote = _quote(_tickers(ib, [contract])[0])
                if not quote:
                    reason = "no usable price for the option right now."
                elif quote[1] > rec["ask"] * 1.10:
                    reason = f"the price rose to {quote[1]:.2f} (offered at {rec['ask']:.2f})."
            if reason:
                _update(trade_id, status="BLOCKED", detail=reason)
                return f"NOT PLACED: {rec['label']}\n{reason}"
            note = raise_cash(ib, cfg, rec["qty"] * rec["ask"] * 100)
            # Recorded before sending, so a crash can never leave an unknown order.
            _update(trade_id, status="ORDERED", ordered_at=_stamp())
            sent = True
            trade = ib.placeOrder(contract, LimitOrder("BUY", rec["qty"], rec["ask"], tif="DAY",
                                                       orderRef=REF + trade_id))
            ib.sleep(3)
            status = trade.orderStatus.status
    except (InsufficientUSD, CashUnavailable) as exc:
        _update(trade_id, status="BLOCKED", detail=str(exc))
        return f"NOT PLACED: {rec['label']}\n{exc}"
    except Exception as exc:
        logger.exception("Option order failed for %s", rec["label"])
        if not sent:
            _update(trade_id, status="BLOCKED", detail=str(exc))
            return f"NOT PLACED: {rec['label']}\n{type(exc).__name__}: {exc}"
        # The order may exist: stay ORDERED, the monitor finds out.
        return f"UNCLEAR: {rec['label']}: {type(exc).__name__}: {exc}\nCheck your orders in IBKR."
    if status in REJECTED:
        _update(trade_id, status="REJECTED", detail=status)
        return f"NOT PLACED: IBKR did not accept {rec['label']} ({status}). Check options permission."
    return (f"OPTION ORDER PLACED: buy {rec['qty']} {rec['label']} at {rec['ask']:.2f} or better, "
            f"good for today ({status})." + (f"\n{note}" if note else ""))


def reject(trade_id: str) -> str:
    rec, problem = _claim(trade_id, "SKIPPED")
    return f"Skipped {rec['label']}." if rec else problem


# --- exits -------------------------------------------------------------------

def exit_reason(ib, rec: dict, bid: float | None, cfg: dict, today) -> str | None:
    c = options_cfg(cfg)
    left = (datetime.strptime(rec["expiry"], "%Y%m%d").date() - today).days
    if left <= int(c["exit_days"]):
        return f"{left} days to expiry"
    if bid is not None and bid <= rec["cost"] * (1 - float(c["stop_loss_pct"]) / 100):
        return f"lost {(1 - bid / rec['cost']) * 100:.0f}% of its cost"
    from .data import indicator_frame
    from .exit_monitor import _daily
    from .strategies import get_strategy
    from .trade_plan import exits_cfg

    df = _daily(ib, broker.stock(ib, rec["symbol"]))
    if df.empty:
        return None
    ind = indicator_frame(df).iloc[-1].to_dict()
    return get_strategy(cfg).exit_signal(ind, rec, cfg.get("strategy", {}).get("params", {}), exits_cfg(cfg))


def _sold(ib, rec: dict) -> tuple[float | None, float | None]:
    """(average sale price, profit) from today's fills, or (None, None) when unknown."""
    fills = [f.execution for f in ib.fills() if f.contract.conId == rec["con_id"] and f.execution.side == "SLD"]
    shares = sum(e.shares for e in fills)
    if not shares:
        return None, None
    price = sum(e.shares * e.price for e in fills) / shares
    return price, (price - rec["cost"]) * rec["qty"] * 100


def _check(ib, cfg: dict, trade_id: str, rec: dict, event) -> None:
    qty, avg = _held(ib, rec["con_id"])
    if rec["status"] == "ORDERED":
        if _working(ib, rec["con_id"], "BUY"):
            return
        if qty:
            _update(trade_id, status="OPEN", qty=qty, cost=round(avg, 4))
            event(f"OPTION BOUGHT: {qty} {rec['label']} at {avg:.2f} ({qty * avg * 100:,.0f} USD).")
        else:
            _update(trade_id, status="NOT_FILLED")
            event(f"OPTION ORDER NOT FILLED: {rec['label']}. Nothing bought.")
        return
    if not qty:
        price, pnl = _sold(ib, rec)
        _update(trade_id, status="CLOSED", exit_price=price, pnl=pnl, closed_at=_stamp())
        event(f"OPTION CLOSED: {rec['label']}"
              + (f" at {price:.2f} ({pnl:+,.0f} USD)." if price is not None else ". Sale price unknown."))
        return
    contract = _contract(ib, rec)
    quote = _quote(_tickers(ib, [contract])[0])
    bid = quote[0] if quote else None
    if rec["status"] == "OPEN":
        reason = exit_reason(ib, rec, bid, cfg, now_ny().date())
        if not reason:
            return
        rec = _update(trade_id, status="CLOSING", exit_reason=reason)
        event(f"SELLING OPTION: {qty} {rec['label']} ({reason})."
              + ("" if bid else "\nNo usable price yet; trying again every few minutes."))
    if bid is None:
        if not _today(rec, "no_price_at") and rec.get("exit_reason"):
            _update(trade_id, no_price_at=_stamp())
            event(f"WARNING: no price to sell {rec['label']}. Consider selling it in IBKR.")
        return
    limit = max(to_tick(bid), 0.01)
    selling = _working(ib, rec["con_id"], "SELL")
    if selling:  # not filled at the last price: follow the market
        if not math.isclose(selling[0].order.lmtPrice, limit):
            selling[0].order.lmtPrice = limit
            ib.placeOrder(contract, selling[0].order)
            ib.sleep(1)
        return
    trade = ib.placeOrder(contract, LimitOrder("SELL", qty, limit, tif="DAY", orderRef=REF + trade_id))
    ib.sleep(3)
    if trade.orderStatus.status in REJECTED and not _today(rec, "sell_rejected_at"):
        _update(trade_id, sell_rejected_at=_stamp())
        event(f"WARNING: IBKR refused the order to sell {rec['label']} ({trade.orderStatus.status}). Sell it in IBKR.")


def monitor_options(cfg: dict, notify=lambda t: None) -> list[str]:
    """Follow orders and positions; sell when an exit rule is met."""
    with _FILE_LOCK:
        for k, r in load().items():  # a crash during the checks: nothing was sent
            if r["status"] == "CHECKING" and parse_datetime(r["expires_at"]) < datetime.now(timezone.utc):
                _update(k, status="BLOCKED", detail="interrupted before any order was sent")
    active = {k: r for k, r in load().items() if r["status"] in ACTIVE}
    if not active or not is_market_open():
        return []
    events = []

    def event(text: str) -> None:
        logger.info(text.replace("\n", " | "))
        events.append(text)
        notify(text)

    _ensure_event_loop()
    with TRADING_LOCK, broker.trading_session(cfg) as ib:
        ib.reqAllOpenOrders()
        ib.reqExecutions()
        ib.sleep(1)
        for trade_id in active:
            rec = load()[trade_id]  # may have changed while waiting for the lock
            if rec["status"] not in ACTIVE:
                continue
            try:
                _check(ib, cfg, trade_id, rec, event)
            except Exception:
                logger.exception("Option check failed for %s", rec["label"])
    return events


def options_text(cfg: dict) -> str:
    c, records = options_cfg(cfg), load().values()
    lines = [f"Option trades: {'on' if c['enabled'] else 'off'} "
             f"(up to {c['premium_pct']}% of the account each, {c['max_positions']} at a time)"]
    for r in records:
        if r["status"] in ACTIVE:
            lines.append(f"- {r['qty']} {r['label']}: {r['status'].lower()}"
                         + (f", paid {r['cost']:.2f}" if r.get("cost") else ""))
    closed = [r["pnl"] for r in records if r["status"] == "CLOSED" and r.get("pnl") is not None]
    if len(lines) == 1:
        lines.append("No open option trades.")
    if closed:
        lines.append(f"Closed: {len(closed)}, {sum(closed):+,.0f} USD in total")
    return "\n".join(lines)
