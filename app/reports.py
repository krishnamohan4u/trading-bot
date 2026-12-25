"""Read-only account reports for Telegram (/positions, /pnl) and the daily summary."""
import csv
import logging
from datetime import datetime, timezone
from pathlib import Path

from .execution import _ensure_event_loop
from .ib_client import IBClient
from .market_hours import now_ny
from .option_positions import is_option, label, multiplier
from .proposal_store import load_registry

logger = logging.getLogger(__name__)

EQUITY_FILE = Path(__file__).resolve().parent.parent / "data" / "equity_history.csv"
REPORT_CLIENT_OFFSET = 40


def _client(cfg: dict, offset: int = REPORT_CLIENT_OFFSET) -> IBClient:
    b = cfg["broker"]
    return IBClient(b["host"], b["port"], int(b["client_id"]) + offset)


def snapshot(cfg: dict, client_offset: int = REPORT_CLIENT_OFFSET) -> dict:
    _ensure_event_loop()
    ib = _client(cfg, client_offset)
    try:
        ib.connect()
        rate = ib.usd_per_base() or 0.0
        items = [
            {
                "symbol": label(it.contract),
                "option": is_option(it.contract),
                "qty": int(it.position),
                "avg_cost": float(it.averageCost) / multiplier(it.contract),
                "price": float(it.marketPrice),
                "value": float(it.marketValue),
                "unrealized": float(it.unrealizedPNL),
                "currency": it.contract.currency,
            }
            for it in ib.ib.portfolio()
            if it.position
        ]
        orders = [
            {
                "symbol": label(t.contract),
                "action": t.order.action,
                "type": t.order.orderType,
                "qty": int(t.order.totalQuantity),
                "price": t.order.auxPrice if t.order.orderType.startswith("STP") else t.order.lmtPrice,
                "status": t.orderStatus.status,
            }
            for t in ib.ib.reqAllOpenOrders()
        ]
        return {
            "equity": ib.get_account_value("NetLiquidation"),
            "cash": ib.get_account_value("TotalCashValue"),
            "daily_pnl": ib.get_daily_pnl(),
            "usd_per_base": rate,
            "positions": items,
            "orders": orders,
        }
    finally:
        ib.disconnect()


def positions_text(snap: dict) -> str:
    lines = [f"Account value: {snap['equity']:,.2f} USD"]
    if not snap["positions"]:
        lines.append("No open positions.")
    for p in snap["positions"]:
        pct = (p["price"] / p["avg_cost"] - 1) * 100 if p["avg_cost"] else 0.0
        if p["qty"] < 0:
            pct = -pct  # sold: a falling price is a gain
        lines.append(
            f"\n{p['symbol']}: {p['qty']} @ {p['avg_cost']:.2f}, now {p['price']:.2f} "
            f"({pct:+.1f}%, {p['unrealized']:+,.0f} {p['currency']})"
        )
        if p.get("option"):
            continue
        protect = [o for o in snap["orders"] if o["symbol"] == p["symbol"] and o["action"] == "SELL"]
        if protect:
            for o in protect:
                lines.append(f"  {o['type']} {o['qty']} @ {o['price']:.2f} ({o['status']})")
        else:
            lines.append("  WARNING: no stop-loss order")
    pending = [o for o in snap["orders"] if o["action"] == "BUY"]
    if pending:
        lines.append("\nPending buy orders:")
        for o in pending:
            lines.append(f"  {o['symbol']} {o['qty']} @ {o['price']:.2f} ({o['status']})")
    return "\n".join(lines)


def pnl_text(snap: dict) -> str:
    daily = snap["daily_pnl"]
    unrealized = sum(p["unrealized"] for p in snap["positions"])
    closed = [
        p for p in load_registry()["proposals"].values()
        if p.get("execution_status") == "POSITION_CLOSED" and p.get("realized_pnl") is not None
    ]
    realized = sum(float(p["realized_pnl"]) for p in closed)
    wins = sum(1 for p in closed if float(p["realized_pnl"]) > 0)
    lines = [
        f"Account value: {snap['equity']:,.2f} USD",
        f"Today: {daily:+,.2f} USD" if daily is not None else "Today: unavailable",
        f"Open positions (unrealized): {unrealized:+,.2f}",
        f"Bot trades closed: {len(closed)} ({wins} winners), realized {realized:+,.2f} USD",
    ]
    history = equity_history()
    if len(history) >= 2:
        first = history[0]
        change = snap["equity"] - first["equity_usd"]
        lines.append(
            f"Since {first['date']}: {change:+,.2f} USD "
            f"({change / first['equity_usd'] * 100:+.2f}%)"
        )
    return "\n".join(lines)


def record_equity(snap: dict) -> None:
    EQUITY_FILE.parent.mkdir(parents=True, exist_ok=True)
    new = not EQUITY_FILE.exists()
    today = now_ny().date().isoformat()
    rows = [r for r in equity_history() if r["date"] != today]
    rows.append({
        "date": today,
        "equity_usd": round(snap["equity"], 2),
        "daily_pnl_usd": round(snap["daily_pnl"], 2) if snap["daily_pnl"] is not None else "",
        "positions": len(snap["positions"]),
    })
    with EQUITY_FILE.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["date", "equity_usd", "daily_pnl_usd", "positions"])
        writer.writeheader()
        writer.writerows(rows)


def equity_history() -> list[dict]:
    if not EQUITY_FILE.exists():
        return []
    with EQUITY_FILE.open(encoding="utf-8") as f:
        return [
            {**r, "equity_usd": float(r["equity_usd"])}
            for r in csv.DictReader(f)
        ]


def daily_summary(cfg: dict, snap: dict | None = None) -> str:
    snap = snap or snapshot(cfg)
    record_equity(snap)
    today = now_ny().date().isoformat()
    todays = [
        p for p in load_registry()["proposals"].values()
        if (p.get("created_at_utc") or p.get("created_at") or "").startswith(today)
        or (p.get("closed_at_utc") or "").startswith(today)
    ]
    placed = sum(1 for p in todays if p.get("managed") and p.get("transmitted_at_utc", "").startswith(today))
    lines = [
        f"DAILY SUMMARY {today}",
        "",
        pnl_text(snap),
        "",
        f"Proposals today: {sum(1 for p in todays if (p.get('created_at_utc') or '').startswith(today))}, orders placed: {placed}",
        "",
        positions_text(snap),
    ]
    return "\n".join(lines)
