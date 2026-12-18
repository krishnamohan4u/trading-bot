"""Restart IB Gateway when it freezes. Runs as its own service on the server.

    python -m app.gateway_watchdog      (deploy/gateway-watchdog.service)

systemd restarts the gateway when it crashes, not when it hangs. This asks it a
real question every 2 minutes. After 10 minutes without a good answer it
restarts the ibgateway service, then waits longer between further restarts
(IBKR may be down for maintenance, and repeated logins could lock the account).

It leaves the gateway alone if you stopped it yourself (systemctl stop).
It never places, changes or cancels an order.
"""
import logging
import subprocess
import time

from .config import load_config
from .gateway_check import gateway_problem
from .logsetup import setup_logging
from .notifications import send_telegram_message

logger = logging.getLogger(__name__)

SERVICE = "ibgateway"
CHECK_SECONDS = 120
DOWN_SECONDS = 600                      # this long without an answer before a restart
BACKOFF_SECONDS = (900, 1800, 3600)     # wait after the 1st, 2nd, 3rd+ restart
CLIENT_OFFSET = 60


def service_state() -> str:
    r = subprocess.run(["systemctl", "is-active", SERVICE], capture_output=True, text=True, timeout=30)
    return r.stdout.strip()


def restart_service() -> bool:
    # reset-failed: a service that crashed too often refuses to start until this is cleared.
    subprocess.run(["sudo", "-n", "systemctl", "reset-failed", SERVICE], capture_output=True, timeout=30)
    r = subprocess.run(["sudo", "-n", "systemctl", "restart", SERVICE], capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        logger.error("Restarting %s failed: %s", SERVICE, r.stderr.strip())
    return r.returncode == 0


class Watchdog:
    def __init__(self, check, state, restart, notify, clock=time.monotonic):
        self.check, self.state, self.restart, self.notify, self.clock = check, state, restart, notify, clock
        self.down_since: float | None = None
        self.restarts = 0
        self.next_restart = 0.0

    def step(self) -> None:
        if self.state() in ("inactive", "deactivating"):  # stopped on purpose
            self.down_since, self.restarts = None, 0
            return
        problem = self.check()
        now = self.clock()
        if problem is None:
            if self.restarts:
                self.notify("IB Gateway is working again after an automatic restart.")
            self.down_since, self.restarts = None, 0
            return
        if self.down_since is None:
            self.down_since, self.next_restart = now, now + DOWN_SECONDS
        logger.warning("Gateway %s for %.0f min", problem, (now - self.down_since) / 60)
        if now < self.next_restart:
            return
        minutes = (now - self.down_since) / 60
        ok = self.restart()
        self.restarts += 1
        wait = BACKOFF_SECONDS[min(self.restarts, len(BACKOFF_SECONDS)) - 1]
        self.next_restart = self.clock() + wait
        logger.warning("Restart %d of %s: %s", self.restarts, SERVICE, "done" if ok else "FAILED")
        text = (f"IB Gateway {problem} for {minutes:.0f} min. "
                + ("Restarting it now" if ok else "The automatic restart FAILED")
                + f" (attempt {self.restarts}).")
        if self.restarts >= 2 or not ok:
            text += (f"\nNext try in {wait // 60} min. It may be IBKR maintenance, or a login problem: "
                     "check the server if it goes on.")
        self.notify(text + "\nStop-loss orders already at IBKR stay active.")


def main() -> None:
    setup_logging("gateway_watchdog")
    cfg = load_config()
    broker, telegram = cfg["broker"], cfg["telegram"]

    def notify(text: str) -> None:
        if telegram["bot_token"] and telegram["chat_id"]:
            send_telegram_message(telegram["bot_token"], telegram["chat_id"], text)

    dog = Watchdog(
        lambda: gateway_problem(broker["host"], int(broker["port"]), int(broker["client_id"]) + CLIENT_OFFSET),
        service_state, restart_service, notify)
    logger.info("Watching %s every %d s", SERVICE, CHECK_SECONDS)
    while True:
        time.sleep(CHECK_SECONDS)
        try:
            dog.step()
        except Exception:
            logger.exception("Watchdog check failed")


if __name__ == "__main__":
    main()
