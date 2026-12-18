"""Heartbeat for an outside watchdog (healthchecks.io), so you hear when the bot can't speak.

If the server, the bot or IB Gateway stops, the bot can't send a Telegram
message about it. Instead it pings a URL every few minutes while all is well;
the watchdog service alerts you (Telegram, email) when the pings stop.

Set HEALTHCHECK_URL in .env, e.g. https://hc-ping.com/<uuid>. Not set = off.
A ping is sent only when IB Gateway's API port answers, so a dead gateway
also stops the pings. Short outages (the nightly gateway restart) fall inside
the watchdog's grace time and raise no alert.
"""
import logging
import os
import re
import socket

import requests

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 300
URL_PATTERN = re.compile(r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9_/-]{8,}$")


def heartbeat_url() -> str | None:
    url = (os.getenv("HEALTHCHECK_URL") or "").strip()
    if not url:
        return None
    if not URL_PATTERN.match(url):
        logger.warning("HEALTHCHECK_URL is not a valid https ping URL; heartbeat off.")
        return None
    return url


def gateway_reachable(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def beat(url: str, host: str, port: int) -> bool:
    """Ping if the gateway answers. Returns True if a ping was sent."""
    if not gateway_reachable(host, port):
        logger.warning("Heartbeat skipped: IB Gateway port %s not answering.", port)
        return False
    try:
        requests.get(url, timeout=10).raise_for_status()
        return True
    except requests.RequestException as exc:
        # The URL is private: log the error type only.
        logger.warning("Heartbeat ping failed (%s).", type(exc).__name__)
        return False
