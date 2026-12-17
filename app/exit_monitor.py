"""Exit monitor: keeps every position protected and applies the exit rules.

Each run:
1. Syncs bot orders with IBKR: entry filled, entry expired, or position closed.
2. Gives every long position without a stop-loss a GTC stop and take-profit
   (positions the bot did not open only when exits.protect_external_positions).
3. For positions the bot opened (market hours only):
   - time exit after exits.max_hold_days trading days,
   - trend exit when the last daily close is below the 50-day average,
   - trailing stop: moves the stop up once the trade is ahead (never down).
Every action is sent to Telegram.
"""
import logging
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from . import broker
from .data import indicator_frame
from .execution import TRADING_LOCK, _ensure_event_loop
from .journal import append_trade_entry
from .market_hours import NY, is_market_open
from .proposal_store import (
    FILLED_STATUSES,
    WORKING_ORDER_STATUSES,
    load_registry,
    managed_proposals,
    parse_datetime,
    update_proposal_fields,
)
from .allocator_symbols import portfolio_symbols
from .strategies import get_strategy
from .symbols import from_ib
from .trade_plan import (
    compute_stop,
    compute_target,
    exits_cfg,
    external_exits_cfg,
    trailing_stop,
)

logger = logging.getLogger(__name__)

JOURNAL = Path(__file__).resolve().parent.parent / "data" / "trade_journal.csv"
STOP_TYPES = {"STP", "STP LMT", "TRAIL", "TRAIL LIMIT"}


def _daily(ib, contract) -> pd.DataFrame:
    bars = ib.reqHistoricalData(contract, "", "1 Y", "1 day", "TRADES", True)
    if not bars:
        return pd.DataFrame()
    df = pd.DataFrame(
        [{"date": pd.Timestamp(b.date), "open": b.open, "high": b.high, "low": b.low,
          "close": b.close, "volume": b.volume} for b in bars]
    ).set_index("date")
    # During the session the last bar is today's partial bar: rules use completed days only.
    today = datetime.now(timezone.utc).astimezone(NY).date()
    if is_market_open() and df.index[-1].date() == today:
        df = df.iloc[:-1]
    return df


def _sell_orders(ib, symbol: str) -> list:
    return [
        t for t in ib.openTrades()
        if from_ib(t.contract.symbol) == symbol and t.order.action == "SELL"
    ]


def _last_sell_price(ib, symbol: str):
    fills = [f for f in ib.fills() if from_ib(f.contract.symbol) == symbol and f.execution.side == "SLD"]
    if not fills:
        return None, None
    fills.sort(key=lambda f: f.execution.time)
    last = fills[-1]
    pnl = sum(f.commissionReport.realizedPNL or 0 for f in fills
              if f.commissionReport and abs(f.commissionReport.realizedPNL or 0) < 1e300)
    return last.execution.avgPrice, pnl


def run_exit_monitor(cfg: dict, notify=lambda text: None) -> list[str]:
    _ensure_event_loop()
    exits = exits_cfg(cfg)
    strat = get_strategy(cfg)
    params = cfg.get("strategy", {}).get("params", {})
    events: list[str] = []
    market_open = is_market_open()

    def event(text: str):
        logger.info(text.replace("\n", " | "))
        events.append(text)
        notify(text)

    with TRADING_LOCK, broker.trading_session(cfg) as ib:
        ib.reqAllOpenOrders()
        ib.reqExecutions()
        ib.sleep(1)

        allocator_syms = portfolio_symbols(cfg)  # core and T-bill holdings: no stops
        held = {
            from_ib(p.contract.symbol): p
            for p in ib.positions()
            if p.contract.secType == "STK" and p.position > 0
            and from_ib(p.contract.symbol) not in allocator_syms
        }
        open_order_ids = {t.order.orderId for t in ib.openTrades()}
        registry = load_registry()

        # 1a. Entry orders: filled or expired?
        for p in managed_proposals(registry, WORKING_ORDER_STATUSES):
            sym = p["symbol"].upper()
            if sym in held:
                update_proposal_fields(
                    p["id"], execution_status="PAPER_ORDER_FILLED",
                    filled_at_utc=datetime.now(timezone.utc).isoformat(),
                    avg_fill_price=float(held[sym].avgCost),
                )
                event(f"FILLED: {sym} {int(held[sym].position)} @ {held[sym].avgCost:.2f}\n"
                      f"Stop {p.get('current_stop_price')} | Target {p.get('target_price')}")
            elif p.get("broker_order_id") not in open_order_ids and not market_open:
                update_proposal_fields(p["id"], execution_status="PAPER_ORDER_EXPIRED")
                event(f"EXPIRED: {sym} entry order did not fill; nothing bought.")

        # 1b. Bot positions that are no longer held: closed by stop, target or exit.
        for p in managed_proposals(load_registry(), FILLED_STATUSES):
            sym = p["symbol"].upper()
            if sym in held:
                continue
            exit_price, pnl = _last_sell_price(ib, sym)
            entry = float(p.get("avg_fill_price") or p["entry_price"])
            size = int(p["size"])
            if exit_price is not None:
                pnl = (exit_price - entry) * size if not pnl else pnl
            risk = entry - float(p.get("initial_stop_price") or p["stop_price"])
            r_mult = ((exit_price - entry) / risk) if (exit_price and risk > 0) else None
            update_proposal_fields(
                p["id"], execution_status="POSITION_CLOSED", status="CLOSED",
                closed_at_utc=datetime.now(timezone.utc).isoformat(),
                exit_price=exit_price, realized_pnl=pnl, exit_reason=p.get("pending_exit_reason", "stop/target"),
            )
            append_trade_entry(JOURNAL, {
                "trade_id": p["id"], "symbol": sym, "side": "LONG",
                "entry_date": (p.get("filled_at_utc") or "")[:10], "entry_price": round(entry, 2),
                "exit_date": datetime.now(timezone.utc).date().isoformat(),
                "exit_price": exit_price, "size": size,
                "pnl_usd": round(pnl, 2) if pnl is not None else None,
                "pnl_pct": round((exit_price / entry - 1) * 100, 2) if exit_price else None,
                "r_multiple": round(r_mult, 2) if r_mult is not None else None,
                "strategy_version": cfg.get("strategy", {}).get("name", ""),
                "notes": p.get("pending_exit_reason", "stop/target"),
            })
            pnl_text = f"{pnl:+,.2f} USD" if pnl is not None else "P&L unknown"
            event(f"CLOSED: {sym} @ {exit_price if exit_price else '?'} ({pnl_text})")

        # 2 + 3. Every held position.
        managed_by_symbol = {
            p["symbol"].upper(): p for p in managed_proposals(load_registry(), FILLED_STATUSES)
        }
        for sym, pos in held.items():
            qty = int(pos.position)
            managed = managed_by_symbol.get(sym)
            if not managed and not external_exits_cfg(cfg).get("protect_external_positions", True):
                continue
            try:
                contract = broker.stock(ib, sym)
                df = _daily(ib, contract)
                if df.empty:
                    continue
                ind = indicator_frame(df).iloc[-1]
                last_close = float(ind["current_price"])
                atr = float(ind["atr_14"]) if pd.notna(ind["atr_14"]) else None
                sells = _sell_orders(ib, sym)
                stops = [t for t in sells if t.order.orderType in STOP_TYPES]

                if not stops:
                    if managed:
                        stop = float(managed.get("current_stop_price") or managed["stop_price"])
                        target = managed.get("target_price")
                    else:
                        ext = external_exits_cfg(cfg)
                        stop = compute_stop(last_close, atr, ext)
                        target = compute_target(last_close, stop, ext)
                    placed = broker.protect_position(ib, sym, qty, stop, target)
                    if managed:
                        update_proposal_fields(managed["id"], broker_stop_order_id=placed["stop_id"],
                                               broker_target_order_id=placed["target_id"])
                    target_text = f" and take-profit {target:.2f}" if target else ""
                    event(
                        f"PROTECTED: {sym} had no stop-loss.\n"
                        f"Added stop {stop:.2f}{target_text} for {qty} shares (GTC)."
                        + ("" if managed else "\n(Position not opened by the bot: protection only.)")
                    )
                    continue

                if not managed or not market_open:
                    continue

                # Time exit.
                filled_at = managed.get("filled_at_utc")
                days_held = 0
                if filled_at:
                    fill_day = parse_datetime(filled_at).astimezone(NY).date()
                    days_held = int((df.index.date > fill_day).sum())
                reason = None
                if days_held >= int(exits["max_hold_days"]):
                    reason = f"time exit after {days_held} trading days"
                else:
                    reason = strat.exit_signal(ind.to_dict(), managed, params, exits)
                if reason:
                    update_proposal_fields(managed["id"], pending_exit_reason=reason)
                    result = broker.close_position(ib, sym, qty)
                    event(f"EXITING: {sym} {qty} shares at market ({reason}). Order {result['order_id']} {result['status']}.")
                    continue

                # Trailing stop (only our own stop order can be modified).
                entry = float(managed.get("avg_fill_price") or managed["entry_price"])
                initial = float(managed.get("initial_stop_price") or managed["stop_price"])
                current = float(managed.get("current_stop_price") or initial)
                since_fill = df[df.index.date >= (fill_day if filled_at else df.index[-1].date())]
                highest = float(since_fill["close"].max()) if not since_fill.empty else last_close
                new_stop = trailing_stop(entry, initial, current, highest, atr, exits)
                own = [t for t in stops if t.order.orderId == managed.get("broker_stop_order_id")]
                if new_stop >= current + 0.01 and own:
                    broker.modify_stop(ib, own[0], new_stop)
                    update_proposal_fields(managed["id"], current_stop_price=new_stop)
                    event(f"STOP RAISED: {sym} {current:.2f} -> {new_stop:.2f} (highest close {highest:.2f})")

            except Exception as exc:
                logger.exception("Exit monitor failed for %s", sym)
                event(f"MONITOR ERROR: {sym}: {type(exc).__name__}: {exc}")

    return events
