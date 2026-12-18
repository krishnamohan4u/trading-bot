"""View-only web dashboard for the trade bot. Python standard library only.

    python3 -m dashboard            (from the trading-bot folder)

It reads one file, data/stats.json, which the bot writes. It never imports the
bot's code, never connects to IB Gateway and has no buttons or forms: GET only.
It listens on 127.0.0.1:8050; put Caddy in front for HTTPS on your domain.

Settings (environment, or DASHBOARD_* lines in the bot's .env):
    DASHBOARD_PASSWORD   required; the page will not start without it
    DASHBOARD_USER       login name, default "krishna"
    DASHBOARD_HOST       default 127.0.0.1 (keep it that way behind Caddy)
    DASHBOARD_PORT       default 8050
    DASHBOARD_STATS_FILE default <repo>/data/stats.json
"""
import base64
import hmac
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

from .render import render_page

logger = logging.getLogger("dashboard")

REPO_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_DIR / ".env"
MIN_PASSWORD_LENGTH = 16
MAX_FAILURES = 10          # failed logins per client ...
FAILURE_WINDOW = 15 * 60   # ... within 15 minutes, then 429 until the window passes

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                               "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow",
}


def load_env_file(path: Path = ENV_FILE) -> None:
    """Read DASHBOARD_* lines from .env. Values already in the environment win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if key.startswith("DASHBOARD_"):
            os.environ.setdefault(key, value.strip().strip('"').strip("'"))


class Settings:
    def __init__(self, user: str, password: str, stats_file: Path):
        if not password:
            raise SystemExit("DASHBOARD_PASSWORD is not set. Add it to .env (see docs/dashboard.md).")
        self.user = user
        self.password = password
        self.stats_file = stats_file

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            user=os.getenv("DASHBOARD_USER", "krishna"),
            password=os.getenv("DASHBOARD_PASSWORD", ""),
            stats_file=Path(os.getenv("DASHBOARD_STATS_FILE", REPO_DIR / "data" / "stats.json")),
        )


class FailedLogins:
    def __init__(self):
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}

    def blocked(self, client: str) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._hits.get(client, []) if now - t < FAILURE_WINDOW]
            self._hits[client] = hits
            return len(hits) >= MAX_FAILURES

    def add(self, client: str) -> None:
        with self._lock:
            self._hits.setdefault(client, []).append(time.monotonic())

    def clear(self, client: str) -> None:
        with self._lock:
            self._hits.pop(client, None)


def check_basic_auth(header: Optional[str], user: str, password: str) -> bool:
    if not header or not header.startswith("Basic "):
        return False
    try:
        raw = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    given_user, sep, given_password = raw.partition(":")
    if not sep:
        return False
    ok_user = hmac.compare_digest(given_user.encode(), user.encode())
    ok_pass = hmac.compare_digest(given_password.encode(), password.encode())
    return ok_user and ok_pass


def read_stats(path: Path) -> Optional[dict]:
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.exception("Could not read %s", path)
        return None


def make_handler(settings: Settings, failures: Optional[FailedLogins] = None):
    failures = failures or FailedLogins()

    class Handler(BaseHTTPRequestHandler):
        server_version = "dashboard"
        sys_version = ""

        def _client(self) -> str:
            # Behind Caddy on the same machine the peer is 127.0.0.1; Caddy sets
            # X-Forwarded-For itself (it does not pass on a client's own value).
            peer = self.client_address[0]
            forwarded = self.headers.get("X-Forwarded-For", "")
            if peer in ("127.0.0.1", "::1") and forwarded:
                return forwarded.split(",")[-1].strip()
            return peer

        def _send(self, code: int, body: bytes, content_type: str, extra: Optional[dict] = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for k, v in {**SECURITY_HEADERS, **(extra or {})}.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _text(self, code: int, text: str, extra: Optional[dict] = None) -> None:
            self._send(code, text.encode(), "text/plain; charset=utf-8", extra)

        def _authorized(self) -> bool:
            client = self._client()
            if failures.blocked(client):
                self._text(429, "Too many failed logins. Try again in 15 minutes.\n")
                return False
            if check_basic_auth(self.headers.get("Authorization"), settings.user, settings.password):
                failures.clear(client)
                return True
            if self.headers.get("Authorization"):
                failures.add(client)
                logger.warning("Failed dashboard login from %s", client)
            self._text(401, "Login required.\n", {"WWW-Authenticate": 'Basic realm="Trade bot", charset="UTF-8"'})
            return False

        def do_GET(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                return self._text(200, "ok\n")
            if path not in ("/", "/api/stats"):
                return self._text(404, "Not found.\n")
            if not self._authorized():
                return
            stats = read_stats(settings.stats_file)
            if path == "/api/stats":
                body = json.dumps(stats if stats is not None else {"error": "no stats yet"}).encode()
                return self._send(200 if stats is not None else 503, body, "application/json")
            self._send(200, render_page(stats).encode(), "text/html; charset=utf-8")

        def do_HEAD(self):  # noqa: N802
            self.do_GET()

        def _not_allowed(self):
            self._text(405, "This dashboard is view-only.\n", {"Allow": "GET, HEAD"})

        do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _not_allowed

        def log_message(self, fmt, *args):  # keep passwords and headers out of logs
            logger.info("%s %s", self._client(), fmt % args)

    return Handler


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_env_file()
    settings = Settings.from_env()
    if len(settings.password) < MIN_PASSWORD_LENGTH:
        # The page is reachable from the internet: a short password could be guessed.
        raise SystemExit(f"DASHBOARD_PASSWORD must be at least {MIN_PASSWORD_LENGTH} characters.")
    host = os.getenv("DASHBOARD_HOST", "127.0.0.1")
    port = int(os.getenv("DASHBOARD_PORT", "8050"))
    server = ThreadingHTTPServer((host, port), make_handler(settings))
    logger.info("Dashboard on http://%s:%s (reading %s)", host, port, settings.stats_file)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
