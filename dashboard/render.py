"""HTML for the dashboard, built only from the stats record (data/stats.json).

No scripts, no forms, no buttons: the page cannot change anything.
Every value from the file is HTML-escaped.
"""
from datetime import datetime, timezone
from html import escape
from typing import Optional
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
STALE_MINUTES = 15
REFRESH_SECONDS = 60

STATUS_WORDS = {
    "PENDING": "Waiting for you",
    "APPROVED": "Approved",
    "REJECTED": "Rejected",
    "EXPIRED": "Expired",
    "CANCELED": "Canceled",
}


def e(value) -> str:
    return escape("" if value is None else str(value), quote=True)


def money(x, sign: bool = False) -> str:
    if x is None:
        return "n/a"
    try:
        x = float(x)
    except (TypeError, ValueError):
        return "n/a"
    return f"{x:+,.2f}" if sign else f"{x:,.2f}"


def tone(x) -> str:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return ""
    return "pos" if x > 0 else "neg" if x < 0 else ""


def ny_time(iso: Optional[str]) -> str:
    if not iso:
        return "unknown"
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00")).astimezone(NY)
    except ValueError:
        return "unknown"
    return dt.strftime("%b %d, %I:%M %p ET").replace(" 0", " ")


def age_minutes(stats: dict, now: Optional[datetime] = None) -> Optional[float]:
    try:
        t = datetime.fromisoformat(str(stats["generated_at_utc"]).replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError):
        return None
    return ((now or datetime.now(timezone.utc)) - t).total_seconds() / 60


def equity_chart(points: list) -> str:
    vals = []
    for p in points or []:
        try:
            vals.append((str(p["date"]), float(p["equity"])))
        except (KeyError, TypeError, ValueError):
            continue
    if len(vals) < 2:
        return '<p class="muted">The account value chart starts after two daily summaries.</p>'
    w, h, pad = 640, 180, 8
    lo, hi = min(v for _, v in vals), max(v for _, v in vals)
    span = (hi - lo) or 1.0
    n = len(vals) - 1
    xy = [(pad + i * (w - 2 * pad) / n, h - pad - (v - lo) / span * (h - 2 * pad))
          for i, (_, v) in enumerate(vals)]
    path = " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}" for i, (x, y) in enumerate(xy))
    first, last = vals[0], vals[-1]
    return (
        f'<svg viewBox="0 0 {w} {h}" class="chart" role="img" '
        f'aria-label="Account value from {e(first[0])} to {e(last[0])}">'
        f'<path d="{path}" fill="none" stroke="currentColor" stroke-width="2" '
        f'stroke-linejoin="round" stroke-linecap="round"/></svg>'
        f'<div class="axis"><span>{e(first[0])}: {money(first[1])}</span>'
        f'<span>low {money(lo)} · high {money(hi)}</span>'
        f'<span>{e(last[0])}: {money(last[1])}</span></div>'
    )


def _table(headers: list[str], rows: list[list[str]], empty: str) -> str:
    if not rows:
        return f'<p class="muted">{e(empty)}</p>'
    head = "".join(f"<th>{e(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def render_page(stats: Optional[dict], now: Optional[datetime] = None) -> str:
    if not stats:
        body = ('<h1>Trade bot</h1><p class="banner">No stats yet. The bot writes them at start-up '
                'and every 5 minutes in market hours. Send /stats in Telegram to write them now.</p>')
        return _page(body)

    parts = ['<h1>Trade bot</h1>']
    parts.append(f'<p class="muted">As of {e(ny_time(stats.get("generated_at_utc")))} · '
                 f'same numbers as /stats in Telegram · view only</p>')

    age = age_minutes(stats, now)
    if age is not None and age > STALE_MINUTES:
        parts.append(f'<p class="banner">These stats are {int(age)} minutes old. Outside market hours they '
                     'update only when you send /stats or tap a proposal.</p>')
    broker = stats.get("broker") or {}
    if not broker.get("connected"):
        parts.append('<p class="banner">IB Gateway was not reachable at the last update, so account figures '
                     f'are from {e(ny_time(broker.get("account_as_of_utc")))}.</p>')

    c = stats.get("controls") or {}
    kill = "ON: no new trades" if c.get("kill_switch") else "off"
    parts.append(
        '<div class="chips">'
        f'<span class="chip {"neg" if c.get("kill_switch") else ""}">Kill switch: {e(kill)}</span>'
        f'<span class="chip">Mode: {e(c.get("approval"))}</span>'
        f'<span class="chip">Strategy: {e(c.get("strategy"))}</span>'
        f'<span class="chip">Core: {e(c.get("core"))}</span>'
        '</div>')

    acct = stats.get("account") or {}
    closed = stats.get("closed_trades") or {}
    since = stats.get("since_start")
    props = stats.get("proposals") or {}
    tiles = [
        ("Account value", money(acct.get("equity")) + " USD", ""),
        ("Today", money(acct.get("daily_pnl"), True), tone(acct.get("daily_pnl"))),
        ("Open positions", money(acct.get("unrealized_pnl"), True), tone(acct.get("unrealized_pnl"))),
        (f"Closed trades ({closed.get('count', 0)}, {closed.get('winners', 0)} won)",
         money(closed.get("realized_pnl"), True), tone(closed.get("realized_pnl"))),
    ]
    edge = closed.get("edge") or {}
    if edge.get("count"):
        tiles.append((f"Per trade ({edge.get('win_rate_pct', 0):.0f}% won)",
                      money(edge.get("expectancy"), True), tone(edge.get("expectancy"))))
    if since:
        tiles.append((f"Since {since.get('date')}",
                      f"{money(since.get('change'), True)} ({float(since.get('pct') or 0):+.2f}%)",
                      tone(since.get("change"))))
    tiles.append(("Proposals waiting", str(props.get("waiting_for_you", 0)), ""))
    parts.append('<div class="tiles">' + "".join(
        f'<div class="tile"><div class="label">{e(lbl)}</div><div class="value {t}">{e(v)}</div></div>'
        for lbl, v, t in tiles) + '</div>')

    parts.append('<h2>Account value</h2>' + equity_chart(stats.get("equity_history")))

    rows = []
    for p in acct.get("positions") or []:
        exits = ", ".join(f"{e(o.get('type'))} {money(o.get('price'))}" for o in p.get("exit_orders") or [])
        if not exits:
            exits = '<span class="neg">no stop</span>' if p.get("no_stop") else '<span class="muted">none (by design)</span>'
        role = {"core": "core", "cash": "T-bills"}.get(p.get("role"), "")
        pct = f"{float(p['change_pct']):+.1f}%" if p.get("change_pct") is not None else "n/a"
        rows.append([
            f'<b>{e(p.get("symbol"))}</b> <span class="muted">{e(role)}</span>',
            e(p.get("qty")), money(p.get("avg_cost")), money(p.get("price")),
            f'<span class="{tone(p.get("change_pct"))}">{e(pct)}</span>',
            f'<span class="{tone(p.get("unrealized"))}">{money(p.get("unrealized"), True)}</span>',
            exits,
        ])
    parts.append('<h2>Open positions</h2>' + _table(
        ["Symbol", "Qty", "Avg cost", "Price", "Change", "Unrealized", "Exit orders"], rows,
        "No open positions."))
    pend = [[e(o.get("symbol")), e(o.get("qty")), e(o.get("type")), money(o.get("price")), e(o.get("status"))]
            for o in acct.get("pending_buys") or []]
    if pend:
        parts.append('<h2>Pending buy orders</h2>' + _table(["Symbol", "Qty", "Type", "Price", "Status"], pend, ""))

    counts = props.get("counts") or {}
    summary = ", ".join(f"{n} {STATUS_WORDS.get(s, s.title()).lower()}" for s, n in counts.items())
    prow = [[
        e(ny_time(p.get("created_at_utc"))), f'<b>{e(p.get("symbol"))}</b>',
        e(STATUS_WORDS.get(p.get("status"), p.get("status"))),
        money(p.get("entry_price")), money(p.get("stop_price")), e(p.get("size")), money(p.get("risk_usd")),
    ] for p in props.get("recent") or []]
    parts.append('<h2>Proposals</h2>' + (f'<p class="muted">All time: {e(summary)}. '
                                          'Approve and reject in Telegram.</p>' if summary else '')
                 + _table(["Created", "Symbol", "Outcome", "Entry", "Stop", "Shares", "Risk"], prow,
                          "No proposals yet."))

    crow = [[
        e(ny_time(t.get("closed_at_utc"))), f'<b>{e(t.get("symbol"))}</b>', e(t.get("size")),
        money(t.get("entry_price")), money(t.get("exit_price")),
        f'<span class="{tone(t.get("realized_pnl"))}">{money(t.get("realized_pnl"), True)}</span>',
        e(t.get("exit_reason")),
    ] for t in closed.get("recent") or []]
    parts.append('<h2>Closed trades</h2>' + _table(
        ["Closed", "Symbol", "Shares", "Entry", "Exit", "P&L", "Reason"], crow, "No closed bot trades yet."))
    return _page("".join(parts))


CSS = """
:root{color-scheme:light dark;--bg:#f7f7f5;--fg:#1d1d1b;--muted:#6b6b66;--card:#fff;--line:#e3e2dc;
--pos:#1f7a3a;--neg:#b3261e;--warn:#fff4d6}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--fg:#ecebe6;--muted:#a09f99;--card:#222220;
--line:#34332f;--pos:#5fc27e;--neg:#ff8a80;--warn:#3a3220}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:980px;margin:0 auto;padding:20px 16px 48px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:28px 0 8px}
.muted{color:var(--muted)}.pos{color:var(--pos)}.neg{color:var(--neg)}
.banner{background:var(--warn);border:1px solid var(--line);border-radius:8px;padding:10px 12px}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:12px 0}
.chip{border:1px solid var(--line);border-radius:999px;padding:3px 10px;font-size:13px;background:var(--card)}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:10px;margin-top:8px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}
.label{color:var(--muted);font-size:13px}.value{font-size:20px;font-weight:600;font-variant-numeric:tabular-nums}
.chart{width:100%;height:auto;color:var(--fg);background:var(--card);border:1px solid var(--line);border-radius:10px}
.axis{display:flex;justify-content:space-between;gap:8px;color:var(--muted);font-size:12px;margin-top:4px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;background:var(--card);
border:1px solid var(--line);border-radius:10px;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);white-space:nowrap;font-size:14px}
th{color:var(--muted);font-weight:500}tr:last-child td{border-bottom:0}
"""


def _page(body: str) -> str:
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<meta http-equiv="refresh" content="{REFRESH_SECONDS}">'
        '<meta name="robots" content="noindex,nofollow">'
        f'<title>Trade bot</title><style>{CSS}</style></head><body><main>{body}</main></body></html>'
    )
