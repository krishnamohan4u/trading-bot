"""Heartbeat for an outside watchdog (healthchecks.io), so you hear when the bot can't speak.

If the server, the bot or IB Gateway stops, the bot can't send a Telegram
message about it. Instead it pings a URL every few minutes while all is well;
the watchdog service alerts you (Telegram, email) when the pings stop.

Set HEALTHCHECK_URL in .env, e.g. https://hc-ping.com/<uuid>. Not set = off.
A ping is sent only when IB Gateway answers a real request, so a dead or frozen
gateway also stops the pings. Short outages (the nightly gateway restart) fall inside
the watchdog's grace time and raise no alert.
"""
import logging
import os
import re

import requests

from .gateway_check import gateway_problem
from .gateway_control import stopped_on_purpose

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 300
CLIENT_OFFSET = 61  # IB client id = broker.client_id + 61 (the watchdog uses +60)
URL_PATTERN = re.compile(r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9_/-]{8,}$")


def heartbeat_url() -> str | None:
    url = (os.getenv("HEALTHCHECK_URL") or "").strip()
    if not url:
        return None
    if not URL_PATTERN.match(url):
        logger.warning("HEALTHCHECK_URL is not a valid https ping URL; heartbeat off.")
        return None
    return url


def beat(url: str, host: str, port: int, client_id: int) -> bool:
    """Ping if the gateway answers. Returns True if a ping was sent."""
    # Stopped with /gateway_stop: the bot is fine and sends its own reminders.
    problem = None if stopped_on_purpose() else gateway_problem(host, port, client_id)
    if problem:
        logger.warning("Heartbeat skipped: IB Gateway %s.", problem)
        return False
    try:
        requests.get(url, timeout=10).raise_for_status()
        return True
    except requests.RequestException as exc:
        # The URL is private: log the error type only.
        logger.warning("Heartbeat ping failed (%s).", type(exc).__name__)
        return False
