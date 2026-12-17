import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app import notifications, stats

NOW = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)  # Monday, 10:00 AM New York

CFG = {
    "execution_mode": "PAPER_APPROVAL_REQUIRED",
    "automation": {"auto_execute": False},
    "strategy": {"name": "turtle_v1"},
    "portfolio": {"core_spy_pct": 30, "core_symbol": "VOO", "idle_cash": "tbills", "cash_symbol": "BIL"},
}

SNAP = {
    "equity": 251234.567,
    "cash": 20000.0,
    "daily_pnl": -321.5,
    "usd_per_base": 0.73,
    "positions": [
        {"symbol": "AAPL", "qty": 50, "avg_cost": 190.0, "price": 195.0, "value": 9750.0,
         "unrealized": 250.0, "currency": "USD"},
        {"symbol": "MSFT", "qty": 10, "avg_cost": 400.0, "price": 380.0, "value": 3800.0,
         "unrealized": -200.0, "currency": "USD"},
        {"symbol": "VOO", "qty": 120, "avg_cost": 500.0, "price": 520.0, "value": 62400.0,
         "unrealized": 2400.0, "currency": "USD"},
    ],
    "orders": [
        {"symbol": "AAPL", "action": "SELL", "type": "STP", "qty": 50, "price": 180.0, "status": "PreSubmitted"},
        {"symbol": "NVDA", "action": "BUY", "type": "LMT", "qty": 20, "price": 150.0, "status": "Submitted"},
    ],
}


def registry():
    def iso(**kw):
        return (NOW + timedelta(**kw)).isoformat()
    return {"proposals": {
        "p1": {"id": "p1", "symbol": "AAPL", "status": "APPROVED", "created_at_utc": iso(days=-3),
               "execution_status": "PAPER_ORDER_ACTIVE", "entry_price": 190, "stop_price": 180,
               "size": 50, "risk_usd": 500},
        "p2": {"id": "p2", "symbol": "TSLA", "status": "REJECTED", "created_at_utc": iso(days=-2)},
        "p3": {"id": "p3", "symbol": "NVDA", "status": "PENDING", "created_at_utc": iso(minutes=-5),
               "expires_at_utc": iso(minutes=25)},
        "p4": {"id": "p4", "symbol": "AMD", "status": "PENDING", "created_at_utc": iso(hours=-2),
               "expires_at_utc": iso(hours=-1, minutes=-30)},
        "p5": {"id": "p5", "symbol": "META", "status": "APPROVED", "created_at_utc": iso(days=-30),
               "execution_status": "POSITION_CLOSED", "realized_pnl": 700.0, "exit_price": 610,
               "closed_at_utc": iso(days=-5), "exit_reason": "20-day low"},
        "p6": {"id": "p6", "symbol": "GS", "status": "APPROVED", "created_at_utc": iso(days=-20),
               "execution_status": "POSITION_CLOSED", "realized_pnl": -300.0, "exit_price": 500,
               "closed_at_utc": iso(days=-10), "exit_reason": "stop"},
    }}


HISTORY = [
    {"date": "2026-11-02", "equity_usd": 250000.0},
    {"date": "2026-12-11", "equity_usd": 251000.0},
]


class BuildStatsTest(unittest.TestCase):
    def build(self, snap=SNAP, previous=None, error=None):
        with patch.object(stats.safety, "stop_file_present", return_value=False):
            return stats.build_stats(CFG, snap, registry=registry(), history=HISTORY,
                                     previous=previous, broker_error=error, now=NOW)

    def test_account_and_positions(self):
        s = self.build()
        self.assertTrue(s["broker"]["connected"])
        self.assertEqual(s["account"]["equity"], 251234.57)
        self.assertEqual(s["account"]["unrealized_pnl"], 2450.0)
        pos = {p["symbol"]: p for p in s["account"]["positions"]}
        self.assertEqual(pos["VOO"]["role"], "core")
        self.assertEqual(pos["AAPL"]["exit_orders"][0]["price"], 180.0)
        self.assertFalse(pos["AAPL"]["no_stop"])
        self.assertTrue(pos["MSFT"]["no_stop"])          # bot trade without a stop: warn
        self.assertFalse(pos["VOO"]["no_stop"])          # core holding: no stop by design
        self.assertEqual(pos["MSFT"]["change_pct"], -5.0)
        self.assertEqual(s["account"]["positions"][-1]["symbol"], "VOO")  # trades first
        self.assertEqual(s["account"]["pending_buys"][0]["symbol"], "NVDA")

    def test_proposals_closed_and_since_start(self):
        s = self.build()
        self.assertEqual(s["proposals"]["waiting_for_you"], 1)
        self.assertEqual(s["proposals"]["counts"],
                         {"APPROVED": 3, "EXPIRED": 1, "PENDING": 1, "REJECTED": 1})
        self.assertEqual(s["proposals"]["recent"][0]["symbol"], "NVDA")   # newest first
        closed = s["closed_trades"]
        self.assertEqual((closed["count"], closed["winners"], closed["realized_pnl"]), (2, 1, 400.0))
        self.assertEqual(closed["recent"][0]["symbol"], "META")
        self.assertEqual(s["since_start"], {"date": "2026-11-02", "change": 1234.57, "pct": 0.49})
        self.assertEqual(len(s["equity_history"]), 2)

    def test_broker_down_keeps_last_account(self):
        first = self.build()
        later = self.build(snap=None, previous=first, error="ConnectionError: refused")
        self.assertFalse(later["broker"]["connected"])
        self.assertEqual(later["broker"]["error"], "ConnectionError: refused")
        self.assertEqual(later["broker"]["account_as_of_utc"], first["broker"]["account_as_of_utc"])
        self.assertEqual(later["account"], first["account"])

    def test_nothing_known_yet(self):
        s = self.build(snap=None)
        self.assertIsNone(s["account"])
        self.assertIn("Account: not read yet", stats.stats_text(s))

    def test_telegram_text(self):
        text = stats.stats_text(self.build())
        self.assertIn("STATS as of Dec 14, 10:00 AM ET", text)
        self.assertIn("Account value: 251,234.57 USD", text)
        self.assertIn("Today: -321.50 USD", text)
        self.assertIn("Bot trades closed: 2 (1 winners), realized +400.00 USD", text)
        self.assertIn("Since 2026-11-02: +1,234.57 USD (+0.49%)", text)
        self.assertIn("VOO (core): 120 @ 500.00", text)
        self.assertIn("WARNING: no stop-loss order", text)
        self.assertIn("1 waiting for you", text)
        self.assertIn("Kill switch: off | Mode: one-tap approval | Strategy: turtle_v1", text)

    def test_no_file_text(self):
        self.assertIn("No stats yet", stats.stats_text(None))


class RefreshTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "stats.json"
        patches = [patch.object(stats, "load_registry", return_value=registry()),
                   patch("app.reports.equity_history", return_value=HISTORY),
                   patch.object(stats.safety, "stop_file_present", return_value=False)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def test_writes_file_that_reads_back(self):
        written = stats.refresh_stats(CFG, snapshot_fn=lambda cfg: SNAP, path=self.path)
        self.assertEqual(stats.read_stats(self.path), written)
        self.assertTrue(written["broker"]["connected"])

    def test_gateway_error_never_raises(self):
        stats.refresh_stats(CFG, snapshot_fn=lambda cfg: SNAP, path=self.path)

        def down(cfg):
            raise ConnectionRefusedError("gateway down")

        s = stats.refresh_stats(CFG, snapshot_fn=down, path=self.path)
        self.assertFalse(s["broker"]["connected"])
        self.assertIn("gateway down", s["broker"]["error"])
        self.assertEqual(s["account"]["equity"], 251234.57)

    def test_light_refresh_keeps_broker_state_and_never_calls_ib(self):
        first = stats.refresh_stats(CFG, snapshot_fn=lambda cfg: SNAP, path=self.path)

        def must_not_call(cfg):
            raise AssertionError("light refresh must not call IB Gateway")

        s = stats.refresh_stats(CFG, use_broker=False, snapshot_fn=must_not_call, path=self.path)
        self.assertEqual(s["broker"], first["broker"])
        self.assertEqual(s["account"], first["account"])

    def test_broken_file_reads_as_none(self):
        self.path.write_text("{not json")
        self.assertIsNone(stats.read_stats(self.path))
        self.assertIsNone(stats.read_stats(Path(self.tmp.name) / "missing.json"))


class DashboardButtonTest(unittest.TestCase):
    def test_no_url_no_button(self):
        with patch.dict(os.environ, {"DASHBOARD_URL": ""}):
            self.assertIsNone(notifications.with_dashboard_button())
            markup = notifications.proposal_buttons("p1", "AAPL")
            self.assertEqual(len(markup["inline_keyboard"]), 1)

    def test_https_url_adds_link_row(self):
        with patch.dict(os.environ, {"DASHBOARD_URL": "https://trades.example.com"}):
            markup = notifications.proposal_buttons("p1", "AAPL")
            self.assertEqual(markup["inline_keyboard"][0][0]["callback_data"], "A:p1")
            self.assertEqual(markup["inline_keyboard"][1],
                             [{"text": "Open dashboard", "url": "https://trades.example.com"}])
            self.assertNotIn("callback_data", markup["inline_keyboard"][1][0])

    def test_plain_http_is_ignored(self):
        with patch.dict(os.environ, {"DASHBOARD_URL": "http://trades.example.com"}):
            self.assertIsNone(notifications.dashboard_url())


class StatsCommandTest(unittest.TestCase):
    def test_stats_command_refreshes_then_reads_the_same_file(self):
        from app import telegram_listener as tl

        calls = {}

        def fake_run(bot_token, chat_id, label, fn, reply_markup=None):
            calls["text"] = fn()
            calls["markup"] = reply_markup

        record = {"generated_at_utc": NOW.isoformat(), "broker": {"connected": True}}
        with patch.object(tl, "run_in_thread", fake_run), \
                patch("app.stats.refresh_stats") as refresh, \
                patch("app.stats.read_stats", return_value=record), \
                patch("app.stats.stats_text", return_value="STATS TEXT") as text, \
                patch.object(tl, "load_config", return_value=CFG), \
                patch.dict(os.environ, {"DASHBOARD_URL": "https://trades.example.com"}):
            self.assertTrue(tl.handle_simple_command("/stats", "token", "chat"))
        refresh.assert_called_once_with(CFG)
        text.assert_called_once_with(record)
        self.assertEqual(calls["text"], "STATS TEXT")
        self.assertEqual(calls["markup"]["inline_keyboard"][0][0]["text"], "Open dashboard")


class SchedulerTest(unittest.TestCase):
    def test_stats_jobs_are_scheduled(self):
        from app.scheduler import build_scheduler

        ids = {job.id for job in build_scheduler().get_jobs()}
        self.assertTrue({"stats", "stats_start", "monitor", "summary"} <= ids)


if __name__ == "__main__":
    unittest.main()
