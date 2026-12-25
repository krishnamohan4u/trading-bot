"""Daily automation on New York market time. Skips weekends and NYSE holidays.

| Time (NY)                      | Job                                          |
|--------------------------------|----------------------------------------------|
| 09:00                          | Health check (IB Gateway reachable, kill switch) |
| scan_time (09:45), then every  | Scan watchlist; proposals or auto orders     |
| scan_every_minutes until 30    | (each symbol is offered once per day)        |
| min before the close           |                                              |
| every N min, 09:35-16:00       | Exit monitor                                 |
| summary_time (16:10)           | Daily summary + account value snapshot       |
| every 5 min, 09:30-16:00       | Stats file for /stats and the dashboard      |
| at start-up                    | Stats file                                   |

Half days (13:00 close): the jobs tied to the close (gateway reminder, a
once-a-day afternoon scan, cash sweep, approval reminder) run 3 hours earlier.
"""
import logging
import time
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger

from . import safety
from .config import load_config
from .execution import _ensure_event_loop
from .gateway_control import stopped_on_purpose
from .market_hours import NY, closes_early, is_market_open, is_trading_day, market_close_ny, now_ny
from .notifications import send_telegram_message

logger = logging.getLogger(__name__)

_stopped_reminder_at: float | None = None  # /gateway_stop in market hours: hourly reminder
_gateway_down_since: float | None = None
_first_scan_day = None  # day whose first scan has run: later scans only report new proposals
MIN_SCAN_MINUTES = 5
HALF_DAY_SHIFT = timedelta(hours=3)  # NYSE half days close at 13:00 instead of 16:00


def _notify(text: str, reply_markup: dict | None = None) -> None:
    cfg = load_config()
    token, chat = cfg["telegram"]["bot_token"], cfg["telegram"]["chat_id"]
    if token and chat:
        send_telegram_message(token, chat, text, reply_markup=reply_markup)
    else:
        logger.info("Telegram not configured: %s", text)


def _job(name: str, needs_open_market: bool = False):
    """Wrap a job: trading days only, kill switch respected, errors reported."""
    def decorator(fn):
        def wrapper():
            if not is_trading_day():
                return
            if needs_open_market and not is_market_open():
                return
            _ensure_event_loop()
            try:
                fn()
            except Exception as exc:
                logger.exception("Job %s failed", name)
                if stopped_on_purpose():
                    _notify(f"Skipped: {name}. You stopped IB Gateway; /gateway_start to log back in.")
                    return
                _notify(f"JOB FAILED: {name}\n{type(exc).__name__}: {exc}")
        wrapper.__name__ = name
        return wrapper
    return decorator


def _half_day(fn):
    """The same job, only on days the market closes early (used for the runs 3 hours earlier)."""
    def wrapper():
        if closes_early():
            fn()
    wrapper.__name__ = f"{fn.__name__} (half day)"
    return wrapper


def _order_audit(cfg: dict, ib) -> str:
    """One line (or a warning) about open orders the bot didn't place."""
    from .order_audit import audit_message, unexpected_orders
    from .proposal_store import load_registry
    from .symbols import from_ib

    try:
        trades = ib.get_open_trades()
        held = {from_ib(p.contract.symbol) for p in ib.get_positions() if p.position}
        return audit_message(unexpected_orders(cfg, trades, load_registry(), held), len(trades))
    except Exception as exc:
        logger.exception("Order check failed")
        return f"Order check failed: {type(exc).__name__}: {exc}"


@_job("health check")
def health_check() -> None:
    global _gateway_down_since
    from .ib_client import IBClient

    cfg = load_config()
    b = cfg["broker"]
    ib = IBClient(b["host"], b["port"], int(b["client_id"]) + 50)
    try:
        ib.connect()
        equity = ib.get_account_value("NetLiquidation")
        _gateway_down_since = None
        kill = "ON - no new trades" if safety.stop_file_present() else "off"
        _notify(f"Good morning. IB Gateway connected.\nAccount: {equity:,.2f} USD\nKill switch: {kill}\n"
                f"{_order_audit(cfg, ib)}")
    except Exception as exc:
        if stopped_on_purpose():
            _notify("Good morning. IB Gateway is still STOPPED (you used /gateway_stop).\n"
                    "Send /gateway_start so the bot can check exits and scan today.")
            return
        _gateway_down_since = _gateway_down_since or time.time()
        _notify(f"IB GATEWAY NOT REACHABLE: {exc}\nStart/log in to IB Gateway before 09:45 New York time.")
    finally:
        ib.disconnect()


def scan_times(scan_time: str, every: int) -> list[tuple[int, int]]:
    """(hour, minute) of each scan: scan_time, then every `every` minutes until 15:30. 0 = once a day."""
    hour, minute = (int(x) for x in scan_time.split(":"))
    if every <= 0:
        return [(hour, minute)]
    if every < MIN_SCAN_MINUTES:
        raise ValueError(f"automation.scan_every_minutes must be 0 or at least {MIN_SCAN_MINUTES}.")
    first = hour * 60 + minute
    return [divmod(t, 60) for t in range(first, max(first, 15 * 60 + 30) + 1, every)]


@_job("stock scan")
def daily_scan() -> None:
    global _first_scan_day
    today = now_ny().date()
    first = _first_scan_day != today
    _first_scan_day = today
    # Repeat scans stop 30 minutes before the close (also on early-close days),
    # so a proposal can still be approved and filled the same day.
    if not first and not is_market_open(datetime.now(timezone.utc) + timedelta(minutes=30)):
        return
    # A late scan on an early-close day (13:00) would find the market shut: prices
    # would be stale and the order would wait for the next day. Skip it.
    if not is_market_open():
        if first:
            _notify("Stock scan skipped: the market is already closed today (early close).")
        return
    if safety.stop_file_present():
        if first:
            _notify("Stock scan skipped: kill switch is ON (/resume to turn it off).")
        return
    from .proposals_runner import run_proposals_loop

    try:
        count = run_proposals_loop(scheduled=True, quiet=not first)
    except (ConnectionError, OSError, TimeoutError) as exc:
        if first:
            raise
        logger.warning("Scan skipped: gateway unavailable (%s)", exc)  # the exit monitor reports outages
        return
    if count == 0 and first:
        every = int(load_config().get("automation", {}).get("scan_every_minutes", 0))
        _notify("First scan done: no stock passed every rule."
                + (f"\nScanning again every {every} min; you will only hear about new proposals." if every > 0 else ""))


@_job("exit monitor", needs_open_market=True)
def exit_monitor() -> None:
    global _gateway_down_since, _stopped_reminder_at
    from .exit_monitor import run_exit_monitor

    if stopped_on_purpose():
        _gateway_down_since = None
        if _stopped_reminder_at is None:
            _stopped_reminder_at = time.time()  # just stopped: the first reminder comes in an hour
        elif time.time() - _stopped_reminder_at >= 3600:
            _stopped_reminder_at = time.time()
            _notify("Reminder: IB Gateway is still stopped, so exits are not being checked.\n"
                    "/gateway_start to log back in.")
        return
    _stopped_reminder_at = None
    try:
        run_exit_monitor(load_config(), notify=_notify)
        if _gateway_down_since:
            _notify("IB Gateway connection restored.")
        _gateway_down_since = None
    except (ConnectionError, OSError, TimeoutError) as exc:
        first = _gateway_down_since is None
        _gateway_down_since = _gateway_down_since or time.time()
        down_min = (time.time() - _gateway_down_since) / 60
        logger.warning("Exit monitor: gateway unavailable (%s)", exc)
        if first or down_min >= 10 and int(down_min) % 30 < 5:
            _notify(f"IB GATEWAY DOWN for {down_min:.0f} min: exits are not being monitored.\n"
                    "Stop-loss and take-profit orders already at IBKR stay active.")


@_job("core rebalance", needs_open_market=True)
def core_rebalance() -> None:
    """First trading day of the month; if it could not be done (gateway down, kill switch,
    not enough US dollars), again on each trading day through the 7th."""
    from .allocator import rebalance_core, rebalanced_this_month

    if rebalanced_this_month():
        return
    if safety.stop_file_present():
        return
    logger.info(rebalance_core(load_config(), notify=_notify))


@_job("covered calls", needs_open_market=True)
def covered_calls() -> None:
    from .covered_calls import manage_calls

    if safety.stop_file_present():
        return
    logger.info(manage_calls(load_config(), notify=_notify))


@_job("covered call expiry", needs_open_market=True)
def covered_calls_expiry() -> None:
    """Afternoon check: buy back a call that expires today near its strike. Runs even with the
    kill switch on, because it only closes risk."""
    from .covered_calls import manage_calls

    logger.info(manage_calls(load_config(), notify=_notify, sell=False))


@_job("option scan", needs_open_market=True)
def option_scan() -> None:
    from .option_trades import scan_options

    logger.info(scan_options(load_config(), notify=_notify))


@_job("option exits", needs_open_market=True)
def option_exits() -> None:
    from .option_trades import monitor_options

    if stopped_on_purpose():
        return
    try:
        monitor_options(load_config(), notify=_notify)
    except (ConnectionError, OSError, TimeoutError) as exc:
        logger.warning("Option exits: gateway unavailable (%s)", exc)  # the exit monitor reports outages


@_job("cash sweep", needs_open_market=True)
def cash_sweep() -> None:
    from .allocator import sweep_cash

    if safety.stop_file_present():
        return
    logger.info(sweep_cash(load_config(), notify=_notify))


@_job("daily summary")
def daily_summary() -> None:
    from .notifications import with_dashboard_button
    from .reports import daily_summary as build, snapshot
    from .stats import refresh_stats

    cfg = load_config()
    snap = snapshot(cfg)
    text = build(cfg, snap=snap)
    try:
        refresh_stats(cfg, snap=snap)
    except Exception:
        logger.exception("Stats update after the summary failed")
    _notify(text, reply_markup=with_dashboard_button())


def waiting_proposals(registry: dict, now: datetime) -> list[dict]:
    """Proposals still waiting for a tap: pending, not expired."""
    from .proposal_store import parse_datetime

    waiting = []
    for p in (registry.get("proposals") or {}).values():
        if p.get("status") != "PENDING":
            continue
        exp = p.get("expires_at_utc")
        if exp and parse_datetime(exp) <= now:
            continue
        waiting.append(p)
    return waiting


@_job("gateway reminder", needs_open_market=True)
def gateway_reminder() -> None:
    """Shortly before the daily scan: time to log back in."""
    if stopped_on_purpose():
        _notify("The stock scan runs in 20 minutes and IB Gateway is stopped.\n"
                "Send /gateway_start now or today's scan is skipped.")


@_job("approval reminder", needs_open_market=True)
def approval_reminder() -> None:
    """5 minutes before the close: the backtest takes every signal, so a missed tap is a missed trade."""
    from .proposal_store import load_registry

    waiting = waiting_proposals(load_registry(), datetime.now(timezone.utc))
    if not waiting:
        return
    close = market_close_ny()
    closing = f"{close:%H:%M}" if close else "the close"
    names = ", ".join(f"{p['symbol']} @ {float(p['entry_price']):.2f}" for p in waiting)
    _notify(f"REMINDER: {len(waiting)} proposal(s) still waiting: {names}.\n"
            f"Approve before {closing} to buy today. "
            "Approved later (until it expires), the order waits for the next open.")


@_job("weekly check")
def weekly_check() -> None:
    from .weekly_report import weekly_report

    _notify(weekly_report(load_config()))


@_job("backup")
def daily_backup() -> None:
    """Records to Telegram; only a failure is reported in words."""
    from .backup import run_backup

    result = run_backup(load_config())
    if "NOT sent" in result:
        _notify(result)


def update_stats() -> None:
    """Write data/stats.json. Never messages Telegram; a gateway problem is
    recorded in the file (the exit monitor already warns about it)."""
    from .stats import refresh_stats

    _ensure_event_loop()
    try:
        refresh_stats(load_config())
    except Exception:
        logger.exception("Stats update failed")


@_job("stats", needs_open_market=True)
def stats_job() -> None:
    update_stats()


def build_scheduler() -> BackgroundScheduler:
    cfg = load_config()
    auto = cfg.get("automation", {})
    scans = scan_times(str(auto.get("scan_time", "09:45")), int(auto.get("scan_every_minutes", 0)))
    sum_h, sum_m = (int(x) for x in str(auto.get("summary_time", "16:10")).split(":"))
    every = int(auto.get("monitor_every_minutes", 5))

    sched = BackgroundScheduler(timezone=NY, job_defaults={"coalesce": True, "max_instances": 1,
                                                           "misfire_grace_time": 300})
    weekdays = "mon-fri"
    sched.add_job(health_check, CronTrigger(day_of_week=weekdays, hour=9, minute=0, timezone=NY),
                  id="health")
    sched.add_job(daily_scan, OrTrigger([CronTrigger(day_of_week=weekdays, hour=h, minute=m, timezone=NY)
                                         for h, m in scans]), id="scan")
    sched.add_job(exit_monitor, CronTrigger(day_of_week=weekdays, hour="9-15", minute=f"*/{every}",
                                            timezone=NY), id="monitor")
    sched.add_job(daily_summary, CronTrigger(day_of_week=weekdays, hour=sum_h, minute=sum_m, timezone=NY),
                  id="summary")
    before = datetime(2000, 1, 1, *scans[0]) - timedelta(minutes=20)
    sched.add_job(gateway_reminder, CronTrigger(day_of_week=weekdays, hour=before.hour, minute=before.minute,
                                                timezone=NY), id="gw_reminder")
    sched.add_job(approval_reminder, CronTrigger(day_of_week=weekdays, hour=15, minute=55, timezone=NY),
                  id="reminder")
    sched.add_job(weekly_check, CronTrigger(day_of_week="fri", hour=17, minute=0, timezone=NY),
                  id="weekly")
    sched.add_job(daily_backup, CronTrigger(day_of_week=weekdays, hour=16, minute=30, timezone=NY),
                  id="backup")
    sched.add_job(core_rebalance, CronTrigger(day="1-7", day_of_week=weekdays, hour=10, minute=0, timezone=NY),
                  id="rebalance")
    sched.add_job(cash_sweep, CronTrigger(day_of_week=weekdays, hour=15, minute=45, timezone=NY),
                  id="sweep")
    sched.add_job(stats_job, CronTrigger(day_of_week=weekdays, hour="9-15", minute="*/5", second=30,
                                         timezone=NY), id="stats")
    sched.add_job(covered_calls, CronTrigger(day_of_week=weekdays, hour=10, minute=30, timezone=NY), id="calls")
    sched.add_job(covered_calls_expiry, CronTrigger(day_of_week=weekdays, hour=15, minute=0, timezone=NY),
                  id="calls_expiry")
    sched.add_job(option_scan, CronTrigger(day_of_week=weekdays, hour=15, minute=46, timezone=NY), id="options")
    sched.add_job(option_exits, CronTrigger(day_of_week=weekdays, hour="9-15", minute=f"2-59/{every}", timezone=NY),
                  id="option_exits")
    # Half days: everything tied to the close, 3 hours earlier. Morning scans and
    # repeat scans already stop by themselves before an early close.
    near_close = [(cash_sweep, 15, 45, "sweep"), (approval_reminder, 15, 55, "reminder"),
                  (covered_calls_expiry, 15, 0, "calls_expiry"), (option_scan, 15, 46, "options")]
    if len(scans) == 1 and scans[0] >= (13, 0):
        near_close += [(daily_scan, *scans[0], "scan"), (gateway_reminder, before.hour, before.minute, "gw_reminder")]
    for fn, h, m, job_id in near_close:
        at = datetime(2000, 1, 1, h, m) - HALF_DAY_SHIFT
        sched.add_job(_half_day(fn), CronTrigger(day_of_week=weekdays, hour=at.hour, minute=at.minute, timezone=NY),
                      id=f"{job_id}_half_day")
    sched.add_job(update_stats, id="stats_start")  # no trigger: runs once, right after start
    return sched
