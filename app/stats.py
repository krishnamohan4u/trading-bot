"""One stats record for Telegram (/stats) and the web dashboard.

The bot writes data/stats.json; /stats and the dashboard only read it, so the
two always show the same numbers and the same "as of" time.

    IB Gateway --(read-only)--> bot --writes--> data/stats.json --> /stats
                                                               \\--> dashboard

Written every 5 minutes in market hours, at start-up, after the daily summary,
on every /stats, and (without asking IB Gateway) a few seconds after an
approve/reject tap. Building the record never places, changes or cancels an
order: it only reads the account, the proposal registry and the equity history.
"""
import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from . import risk_checks, safety
from .proposal_store import atomic_write_json, load_registry

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
STATS_FILE = BASE_DIR / "data" / "stats.json"
SCHEMA_VERSION = 1
STATS_CLIENT_OFFSET = 45      # IB client id = broker.client_id + 45 (reports use +40)
RECENT_PROPOSALS = 25
RECENT_CLOSED = 25
EQUITY_POINTS = 400           # about a year and a half of daily values
NY = ZoneInfo("America/New_York")

_write_lock = threading.Lock()


def _num(value, digits: int = 2) -> Optional[float]:
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _role(symbol: str, cfg: dict) -> str:
    portfolio = cfg.get("portfolio", {}) or {}
    if symbol == portfolio.get("core_symbol", "VOO"):
        return "core"
    if symbol == portfolio.get("cash_symbol", "BIL"):
        return "cash"
    return "trade"


def _effective_status(p: dict, now: datetime) -> str:
    """PENDING past its expiry shows as EXPIRED (the registry catches up on the next tap)."""
    status = str(p.get("status") or "UNKNOWN")
    if status == "PENDING" and p.get("expires_at_utc"):
        try:
            if datetime.fromisoformat(p["expires_at_utc"].replace("Z", "+00:00")) <= now:
                return "EXPIRED"
        except ValueError:
            pass
    return status


def _proposals_section(registry: dict, now: datetime) -> dict:
    proposals = list(registry.get("proposals", {}).values())
    counts: dict = {}
    for p in proposals:
        s = _effective_status(p, now)
        counts[s] = counts.get(s, 0) + 1

    def created(p):
        return p.get("created_at_utc") or p.get("created_at") or ""

    recent = sorted(proposals, key=created, reverse=True)[:RECENT_PROPOSALS]
    return {
        "waiting_for_you": counts.get("PENDING", 0),
        "counts": dict(sorted(counts.items())),
        "recent": [
            {
                "id": p.get("id"),
                "symbol": p.get("symbol"),
                "side": p.get("side"),
                "status": _effective_status(p, now),
                "execution_status": p.get("execution_status"),
                "entry_price": _num(p.get("entry_price")),
                "stop_price": _num(p.get("stop_price")),
                "size": p.get("size"),
                "risk_usd": _num(p.get("risk_usd")),
                "created_at_utc": created(p) or None,
                "decision_at_utc": p.get("decision_at_utc"),
                "expires_at_utc": p.get("expires_at_utc"),
            }
            for p in recent
        ],
    }


def _closed_section(registry: dict) -> dict:
    closed = [
        p for p in registry.get("proposals", {}).values()
        if p.get("execution_status") == "POSITION_CLOSED" and p.get("realized_pnl") is not None
    ]
    closed.sort(key=lambda p: p.get("closed_at_utc") or "", reverse=True)
    pnls = [float(p["realized_pnl"]) for p in closed]
    return {
        "count": len(closed),
        "winners": sum(1 for x in pnls if x > 0),
        "realized_pnl": round(sum(pnls), 2),
        # Page 5: win rate x average win - loss rate x average loss.
        "edge": risk_checks.expectancy(pnls),
        "recent": [
            {
                "symbol": p.get("symbol"),
                "size": p.get("size"),
                "entry_price": _num(p.get("avg_fill_price") or p.get("entry_price")),
                "exit_price": _num(p.get("exit_price")),
                "realized_pnl": _num(p.get("realized_pnl")),
                "exit_reason": p.get("exit_reason"),
                "closed_at_utc": p.get("closed_at_utc"),
            }
            for p in closed[:RECENT_CLOSED]
        ],
    }


def _account_section(snap: dict, cfg: dict) -> dict:
    positions = []
    for p in snap.get("positions", []):
        avg = float(p.get("avg_cost") or 0)
        price = float(p.get("price") or 0)
        stops = [
            {"type": o["type"], "qty": o["qty"], "price": _num(o["price"]), "status": o["status"]}
            for o in snap.get("orders", [])
            if o["symbol"] == p["symbol"] and o["action"] == "SELL"
        ]
        positions.append({
            "symbol": p["symbol"],
            "role": _role(p["symbol"], cfg),
            "qty": p["qty"],
            "avg_cost": _num(avg),
            "price": _num(price),
            "value": _num(p.get("value")),
            "unrealized": _num(p.get("unrealized")),
            "change_pct": _num((price / avg - 1) * 100, 1) if avg else None,
            "currency": p.get("currency", "USD"),
            "exit_orders": stops,
            # Core and cash holdings are not stopped on purpose.
            "no_stop": not stops and _role(p["symbol"], cfg) == "trade",
        })
    positions.sort(key=lambda x: (x["role"] != "trade", -(x["value"] or 0)))
    pending = [
        {"symbol": o["symbol"], "qty": o["qty"], "type": o["type"],
         "price": _num(o["price"]), "status": o["status"]}
        for o in snap.get("orders", []) if o["action"] == "BUY"
    ]
    daily = snap.get("daily_pnl")
    return {
        "equity": _num(snap.get("equity")),
        "cash": _num(snap.get("cash")),
        "daily_pnl": _num(daily) if daily is not None else None,
        "unrealized_pnl": round(sum(float(p.get("unrealized") or 0) for p in snap.get("positions", [])), 2),
        "positions": positions,
        "pending_buys": pending,
    }


def _since_start(history: list[dict], equity: Optional[float]) -> Optional[dict]:
    if not history or equity is None:
        return None
    first = history[0]
    base = float(first["equity_usd"])
    if base <= 0:
        return None
    change = equity - base
    return {"date": first["date"], "change": round(change, 2), "pct": round(change / base * 100, 2)}


def build_stats(
    cfg: dict,
    snap: Optional[dict],
    registry: Optional[dict] = None,
    history: Optional[list[dict]] = None,
    previous: Optional[dict] = None,
    broker_error: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Pure function: same inputs, same record. snap=None keeps the last known account."""
    now = now or datetime.now(timezone.utc)
    registry = registry if registry is not None else load_registry()
    if history is None:
        from .reports import equity_history
        history = equity_history()

    if snap is not None:
        account = _account_section(snap, cfg)
        account_as_of = now.isoformat()
    elif previous and previous.get("account"):
        account = previous["account"]
        account_as_of = (previous.get("broker") or {}).get("account_as_of_utc")
    else:
        account, account_as_of = None, None

    auto = cfg.get("automation", {}) or {}
    portfolio = cfg.get("portfolio", {}) or {}
    return {
        "schema": SCHEMA_VERSION,
        "generated_at_utc": now.isoformat(),
        "broker": {
            "connected": snap is not None,
            "account_as_of_utc": account_as_of,
            "error": broker_error,
        },
        "controls": {
            "kill_switch": safety.stop_file_present(),
            "execution_mode": cfg.get("execution_mode"),
            "approval": "auto" if auto.get("auto_execute") else "one-tap approval",
            "strategy": (cfg.get("strategy") or {}).get("name"),
            "core": f"{portfolio.get('core_spy_pct', 0)}% in {portfolio.get('core_symbol', 'VOO')}",
            "idle_cash": portfolio.get("cash_symbol") if portfolio.get("idle_cash") else None,
        },
        "account": account,
        "since_start": _since_start(history, account["equity"] if account else None),
        "closed_trades": _closed_section(registry),
        "proposals": _proposals_section(registry, now),
        "equity_history": [
            {"date": r["date"], "equity": _num(r["equity_usd"])} for r in history[-EQUITY_POINTS:]
        ],
    }


def write_stats(stats: dict, path: Path = STATS_FILE) -> None:
    with _write_lock:
        atomic_write_json(path, stats)


def read_stats(path: Path = STATS_FILE) -> Optional[dict]:
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.exception("Could not read %s", path)
        return None


def refresh_stats(
    cfg: dict,
    use_broker: bool = True,
    snap: Optional[dict] = None,
    snapshot_fn: Optional[Callable[[dict], dict]] = None,
    path: Path = STATS_FILE,
) -> dict:
    """Build and write the record. A broker problem never raises: the last
    known account figures are kept and the record says IB Gateway was not reached.
    use_broker=False is the light refresh: proposals and controls only."""
    previous = read_stats(path)
    error = None
    if snap is None and use_broker:
        try:
            if snapshot_fn is None:
                from .reports import snapshot
                snap = snapshot(cfg, client_offset=STATS_CLIENT_OFFSET)
            else:
                snap = snapshot_fn(cfg)
        except Exception as exc:  # gateway down, timeout, not logged in ...
            logger.warning("Stats: account not read (%s)", exc)
            error = f"{type(exc).__name__}: {exc}"[:200]
    stats = build_stats(cfg, snap, previous=previous, broker_error=error)
    if snap is None and not use_broker and previous and previous.get("broker"):
        stats["broker"] = previous["broker"]
    write_stats(stats, path)
    return stats


# ---------------------------------------------------------------- formatting

def ny_time(iso: Optional[str]) -> str:
    if not iso:
        return "unknown"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(NY)
    except ValueError:
        return "unknown"
    return dt.strftime("%b %d, %I:%M %p ET").replace(" 0", " ")


def age_minutes(stats: dict, now: Optional[datetime] = None) -> Optional[float]:
    try:
        t = datetime.fromisoformat(stats["generated_at_utc"].replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError):
        return None
    return ((now or datetime.now(timezone.utc)) - t).total_seconds() / 60


def _money(x: Optional[float], sign: bool = False) -> str:
    if x is None:
        return "n/a"
    return f"{x:+,.2f}" if sign else f"{x:,.2f}"


STATUS_WORDS = {
    "PENDING": "waiting for you",
    "APPROVED": "approved",
    "REJECTED": "rejected",
    "EXPIRED": "expired",
    "CANCELED": "canceled",
}


def edge_lines(edge: Optional[dict], min_trades: int = risk_checks.DEFAULTS["min_trades_for_stats"]) -> list[str]:
    """Win rate, average win and loss, and the average result per trade."""
    if not edge or not edge.get("count"):
        return []
    needed = edge.get("needed_win_rate_pct")
    win = f"Win rate {edge['win_rate_pct']:.0f}%" + (f" (needs {needed:.0f}%)" if needed is not None else "")
    lines = [f"{win}, avg win {_money(edge['avg_win'])}, avg loss {_money(edge['avg_loss'])}, "
             f"per trade {_money(edge['expectancy'], True)} USD"]
    if edge["count"] < min_trades:
        lines.append(f"Only {edge['count']} closed trades: too few to trust yet (aim for {min_trades}+).")
    return lines


def stats_text(stats: Optional[dict]) -> str:
    """The Telegram /stats message, built only from the stats record."""
    if not stats:
        return "No stats yet. They are written every 5 minutes in market hours."
    lines = [f"STATS as of {ny_time(stats.get('generated_at_utc'))}"]
    broker = stats.get("broker") or {}
    if not broker.get("connected"):
        lines.append(f"IB Gateway not reachable; account figures from {ny_time(broker.get('account_as_of_utc'))}")
    acct = stats.get("account")
    lines.append("")
    if acct:
        lines.append(f"Account value: {_money(acct.get('equity'))} USD")
        lines.append(f"Today: {_money(acct.get('daily_pnl'), True)} USD")
        lines.append(f"Open positions (unrealized): {_money(acct.get('unrealized_pnl'), True)}")
    else:
        lines.append("Account: not read yet")
    closed = stats.get("closed_trades") or {}
    lines.append(f"Bot trades closed: {closed.get('count', 0)} ({closed.get('winners', 0)} winners), "
                 f"realized {_money(closed.get('realized_pnl'), True)} USD")
    lines.extend(edge_lines(closed.get("edge")))
    since = stats.get("since_start")
    if since:
        lines.append(f"Since {since['date']}: {_money(since['change'], True)} USD ({since['pct']:+.2f}%)")

    if acct:
        positions = acct.get("positions") or []
        lines.append("")
        lines.append(f"Positions ({len(positions)}):" if positions else "No open positions.")
        for p in positions:
            tag = {"core": " (core)", "cash": " (T-bills)"}.get(p["role"], "")
            pct = f"{p['change_pct']:+.1f}%" if p.get("change_pct") is not None else "n/a"
            stop = ", ".join(f"{o['type']} {_money(o['price'])}" for o in p.get("exit_orders") or [])
            lines.append(f"{p['symbol']}{tag}: {p['qty']} @ {_money(p['avg_cost'])}, now {_money(p['price'])} "
                         f"({pct}, {_money(p.get('unrealized'), True)})")
            if stop:
                lines.append(f"  exits: {stop}")
            elif p.get("no_stop"):
                lines.append("  WARNING: no stop-loss order")
        for o in acct.get("pending_buys") or []:
            lines.append(f"Pending buy: {o['symbol']} {o['qty']} @ {_money(o['price'])} ({o['status']})")

    props = stats.get("proposals") or {}
    counts = props.get("counts") or {}
    if counts:
        parts = [f"{n} {STATUS_WORDS.get(s, s.lower())}" for s, n in counts.items()]
        lines.extend(["", "Proposals: " + ", ".join(parts)])

    c = stats.get("controls") or {}
    lines.extend(["", f"Kill switch: {'ON' if c.get('kill_switch') else 'off'} | "
                      f"Mode: {c.get('approval')} | Strategy: {c.get('strategy')}"])
    return "\n".join(lines)


def refresh_later(cfg_loader: Callable[[], dict], seconds: float = 5.0) -> None:
    """Light refresh (no IB Gateway call) shortly after an approve/reject tap."""
    def go():
        try:
            refresh_stats(cfg_loader(), use_broker=False)
        except Exception:
            logger.exception("Light stats refresh failed")

    t = threading.Timer(seconds, go)
    t.daemon = True
    t.start()
