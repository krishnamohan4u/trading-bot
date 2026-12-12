import base64
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from dashboard import render, server
from tests.test_stats import CFG, HISTORY, NOW, SNAP, registry

REPO = Path(__file__).resolve().parent.parent


def sample_stats():
    from app import stats
    with patch.object(stats.safety, "stop_file_present", return_value=False):
        return stats.build_stats(CFG, SNAP, registry=registry(), history=HISTORY, now=NOW)


class DashboardServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "stats.json"
        self.stats = sample_stats()
        self.file.write_text(json.dumps(self.stats))
        settings = server.Settings("krishna", "correct horse battery", self.file)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(settings))
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def get(self, path, password="correct horse battery", method="GET", user="krishna"):
        req = urllib.request.Request(self.base + path, method=method)
        if password is not None:
            token = base64.b64encode(f"{user}:{password}".encode()).decode()
            req.add_header("Authorization", f"Basic {token}")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, dict(r.headers), r.read().decode()
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers), err.read().decode()

    def test_login_required(self):
        code, headers, _ = self.get("/", password=None)
        self.assertEqual(code, 401)
        self.assertIn("Basic", headers["WWW-Authenticate"])
        self.assertEqual(self.get("/", password="wrong")[0], 401)
        self.assertEqual(self.get("/", user="someone")[0], 401)
        self.assertEqual(self.get("/api/stats", password=None)[0], 401)

    def test_page_shows_the_stats_file(self):
        code, headers, body = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn("251,234.57 USD", body)
        self.assertIn("-321.50", body)
        self.assertIn("Dec 14, 10:00 AM ET", body)
        self.assertIn("META", body)
        self.assertIn("no stop", body)
        self.assertNotIn("<script", body.lower())
        self.assertNotIn("<form", body.lower())
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_api_returns_the_same_record(self):
        code, _, body = self.get("/api/stats")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), self.stats)

    def test_view_only(self):
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            self.assertEqual(self.get("/", method=method)[0], 405)
        self.assertEqual(self.get("/kill")[0], 404)
        self.assertEqual(self.get("/../.env")[0], 404)

    def test_health_needs_no_login(self):
        self.assertEqual(self.get("/healthz", password=None)[:1], (200,))

    def test_no_file_yet(self):
        self.file.unlink()
        code, _, body = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn("No stats yet", body)
        self.assertEqual(self.get("/api/stats")[0], 503)

    def test_lockout_after_repeated_failures(self):
        for _ in range(server.MAX_FAILURES):
            self.assertEqual(self.get("/", password="wrong")[0], 401)
        self.assertEqual(self.get("/")[0], 429)  # even the right password waits


class RenderTest(unittest.TestCase):
    def test_values_are_escaped(self):
        s = sample_stats()
        s["account"]["positions"][0]["symbol"] = "<script>alert(1)</script>"
        s["closed_trades"]["recent"][0]["exit_reason"] = '"><img src=x onerror=alert(1)>'
        html = render.render_page(s, now=NOW)
        self.assertNotIn("<script>alert", html)
        self.assertNotIn("<img src=x", html)
        self.assertIn("&lt;script&gt;", html)

    def test_stale_and_gateway_banners(self):
        s = sample_stats()
        s["broker"]["connected"] = False
        html = render.render_page(s, now=NOW.replace(hour=17))
        self.assertIn("120 minutes old", html)
        self.assertIn("IB Gateway was not reachable", html)

    def test_same_numbers_as_telegram(self):
        from app import stats
        s = sample_stats()
        text, html = stats.stats_text(s), render.render_page(s, now=NOW)
        for figure in ("251,234.57", "-321.50", "+400.00", "+1,234.57"):
            self.assertIn(figure, text)
            self.assertIn(figure, html)


class SettingsTest(unittest.TestCase):
    def test_password_required(self):
        with self.assertRaises(SystemExit):
            server.Settings("krishna", "", Path("x"))

    def test_basic_auth_parsing(self):
        good = "Basic " + base64.b64encode(b"krishna:pw:with:colons").decode()
        self.assertTrue(server.check_basic_auth(good, "krishna", "pw:with:colons"))
        self.assertFalse(server.check_basic_auth("Basic !!!", "krishna", "pw"))
        self.assertFalse(server.check_basic_auth("Bearer abc", "krishna", "pw"))
        self.assertFalse(server.check_basic_auth(None, "krishna", "pw"))

    def test_env_file_only_dashboard_keys(self):
        import os
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / ".env"
            env.write_text("TELEGRAM_BOT_TOKEN=secret\nDASHBOARD_PASSWORD='abc def'\n# c\n")
            with patch.dict(os.environ, {}, clear=True):
                server.load_env_file(env)
                self.assertEqual(os.environ.get("DASHBOARD_PASSWORD"), "abc def")
                self.assertNotIn("TELEGRAM_BOT_TOKEN", os.environ)

    def test_dashboard_never_imports_bot_code(self):
        out = subprocess.run(
            [sys.executable, "-c",
             "import sys, dashboard.server; "
             "print(sorted(m for m in sys.modules if m == 'app' or m.startswith('app.') "
             "or m.startswith('ib_insync') or m.startswith('ibapi')))"],
            cwd=REPO, capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip(), "[]")


if __name__ == "__main__":
    unittest.main()
