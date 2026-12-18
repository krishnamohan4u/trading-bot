"""Stop and start IB Gateway from Telegram, so you can use its IBKR login elsewhere.

/gateway_stop   log the bot out of IBKR (waits for any order in progress)
/gateway_start  log back in and report when it really answers
/gateway        is it running and connected?

A gateway stopped this way stays stopped: the watchdog leaves it alone and the
bot reminds you. Restarting the bot or the server starts it again.
"""
import logging
import subprocess
import time

from .gateway_check import gateway_problem

logger = logging.getLogger(__name__)

SERVICE = "ibgateway"
CLIENT_OFFSET = 62          # IB client id = broker.client_id + 62
START_WAIT_SECONDS = 240
NOT_HERE = "This works only on the server, where IB Gateway runs as a service."


def service_state() -> str:
    """active, activating, inactive (stopped on purpose), failed ... or "" if unknown."""
    try:
        r = subprocess.run(["systemctl", "is-active", SERVICE], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip()


def stopped_on_purpose() -> bool:
    return service_state() in ("inactive", "deactivating")


def _systemctl(action: str) -> bool:
    try:
        r = subprocess.run(["sudo", "-n", "systemctl", action, SERVICE], capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.error("systemctl %s %s: %s", action, SERVICE, type(exc).__name__)
        return False
    if r.returncode != 0:
        logger.error("systemctl %s %s failed: %s", action, SERVICE, r.stderr.strip())
    return r.returncode == 0


def restart_service() -> bool:
    if service_state() == "failed":  # crashed too often: clear that first or it won't start
        _systemctl("reset-failed")
    return _systemctl("restart")


def _problem(cfg: dict) -> str | None:
    b = cfg["broker"]
    return gateway_problem(b["host"], int(b["port"]), int(b["client_id"]) + CLIENT_OFFSET)


def status_text(cfg: dict) -> str:
    state = service_state()
    if not state:
        return NOT_HERE
    if state in ("inactive", "deactivating"):
        return "IB Gateway is STOPPED. The bot can't scan, trade or check exits.\n/gateway_start to log back in."
    problem = _problem(cfg)
    if problem:
        return f"IB Gateway is running but {problem}.\n/gateway_start restarts it."
    return "IB Gateway is running and connected to IBKR.\n/gateway_stop to use the login elsewhere."


def stop_gateway() -> str:
    from .execution import TRADING_LOCK

    state = service_state()
    if not state:
        return NOT_HERE
    if state == "inactive":
        return "IB Gateway is already stopped. /gateway_start to log back in."
    # Never cut the connection halfway through placing or changing an order.
    if not TRADING_LOCK.acquire(timeout=90):
        return "Not stopped: the bot is working on an order. Try again in a minute."
    try:
        if not _systemctl("stop"):
            return "Could not stop IB Gateway. It may still be logged in; check the server."
    finally:
        TRADING_LOCK.release()
    return ("IB Gateway stopped. You can use its login elsewhere now.\n"
            "Until you send /gateway_start, the bot can't scan, trade or check exits. "
            "Stop-loss orders already at IBKR stay active.\n"
            "Log out of the other place before you start it again.")


def start_gateway(cfg: dict, sleep=time.sleep, clock=time.monotonic) -> str:
    state = service_state()
    if not state:
        return NOT_HERE
    if state == "active" and _problem(cfg) is None:
        return "IB Gateway is already running and connected to IBKR."
    if not restart_service():
        return "Could not start IB Gateway; check the server."
    deadline = clock() + START_WAIT_SECONDS
    problem = "not answering"
    while clock() < deadline:
        sleep(15)
        problem = _problem(cfg)
        if problem is None:
            return "IB Gateway is logged in again. The bot is back to normal."
    return (f"IB Gateway was started but is {problem} after {START_WAIT_SECONDS // 60} min. "
            "Check that you logged out elsewhere, then send /gateway.")
