import contextlib
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

from app import allocator, market_hours, safety, scheduler, telegram_listener, usd_cash
from app.market_hours import NY

HALF_DAY, FULL_DAY, HOLIDAY = date(2026, 12, 24), date(2026, 12, 28), date(2026, 12, 25)
CFG = {"automation": {"scan_time": "15:40", "scan_every_minutes": 0},
       "telegram": {"bot_token": "", "chat_id": ""},
       "portfolio": {"core_spy_pct": 50, "core_symbol": "VOO", "idle_cash": "none", "cash_symbol": "BIL",
                     "cash_buffer_pct": 3.0, "rebalance_band_pct": 2.0},
       "broker": {"host": "x", "port": 4002, "client_id": 1}}


def jobs(auto):
    with patch.object(scheduler, "load_config", return_value={**CFG, "automation": auto}):
        return {j.id: j for j in scheduler.build_scheduler().get_jobs()}


class Calendar(unittest.TestCase):
    def test_closing_times(self):
        self.assertEqual(f"{market_hours.market_close_ny(HALF_DAY):%H:%M}", "13:00")
        self.assertEqual(f"{market_hours.market_close_ny(FULL_DAY):%H:%M}", "16:00")
        self.assertIsNone(market_hours.market_close_ny(HOLIDAY))
        self.assertEqual([market_hours.closes_early(d) for d in (HALF_DAY, FULL_DAY, HOLIDAY)],
                         [True, False, False])


class HalfDayJobs(unittest.TestCase):
    def fire_time(self, job):
        at = job.trigger.get_next_fire_time(None, datetime(2026, 12, 24, 0, 1, tzinfo=NY))
        return f"{at:%H:%M}"

    def test_jobs_run_three_hours_earlier(self):
        found = jobs(CFG["automation"])
        self.assertEqual({k: self.fire_time(found[f"{k}_half_day"])
                          for k in ("gw_reminder", "scan", "sweep", "reminder")},
                         {"gw_reminder": "12:20", "scan": "12:40", "sweep": "12:45", "reminder": "12:55"})
        self.assertEqual(self.fire_time(found["scan"]), "15:40")  # normal days unchanged

    def test_morning_scans_are_not_shifted(self):
        for auto in ({"scan_time": "09:45", "scan_every_minutes": 15}, {"scan_time": "09:45"}):
            self.assertNotIn("scan_half_day", jobs(auto))

    def test_early_run_only_on_half_days(self):
        fn = MagicMock(__name__="job")
        for early, calls in ((False, 0), (True, 1)):
            with patch.object(scheduler, "closes_early", return_value=early):
                scheduler._half_day(fn)()
            self.assertEqual(fn.call_count, calls)

    def test_half_day_scans_once_at_1240_and_stays_quiet_at_1540(self):
        def at(hour, minute):
            now = datetime(2026, 12, 24, hour, minute, tzinfo=NY)
            clock = MagicMock(wraps=datetime)
            clock.now.side_effect = lambda tz=None: now.astimezone(tz or timezone.utc)
            return now, clock

        early = jobs(CFG["automation"])["scan_half_day"].func
        stop = Path(tempfile.mkdtemp()) / "STOP"
        with patch.object(scheduler, "_first_scan_day", None), patch.object(scheduler, "_notify") as notify, \
                patch.object(safety, "STOP_FILE", stop), \
                patch("app.proposals_runner.run_proposals_loop", return_value=1) as scan:
            for fn, (now, clock) in ((early, at(12, 40)), (scheduler.daily_scan, at(15, 40))):
                with patch.object(scheduler, "now_ny", return_value=now), \
                        patch.object(market_hours, "now_ny", return_value=now), \
                        patch.object(scheduler, "datetime", clock), patch.object(market_hours, "datetime", clock):
                    fn()
        scan.assert_called_once()
        notify.assert_not_called()

    def test_reminder_names_the_real_closing_time(self):
        waiting = [{"symbol": "AAPL", "entry_price": 200}]
        with patch.object(scheduler, "is_trading_day", return_value=True), \
                patch.object(scheduler, "is_market_open", return_value=True), \
                patch.object(scheduler, "waiting_proposals", return_value=waiting), \
                patch("app.proposal_store.load_registry", return_value={}), \
                patch.object(scheduler, "market_close_ny", return_value=market_hours.market_close_ny(HALF_DAY)), \
                patch.object(scheduler, "_notify") as notify:
            scheduler.approval_reminder()
        self.assertIn("before 13:00", notify.call_args.args[0])


class ManualScan(unittest.TestCase):
    def first_message(self, is_open):
        with patch.object(telegram_listener, "send_telegram_message") as send, \
                patch.object(telegram_listener.threading, "Thread"), \
                patch.object(telegram_listener, "GENERATE_LOCK"), \
                patch("app.market_hours.is_market_open", return_value=is_open):
            telegram_listener.handle_generate_command("t", "1", {"chat": {"id": 1}})
        return send.call_args.kwargs["text"]

    def test_generate_warns_when_the_market_is_closed(self):
        self.assertIn("market is closed", self.first_message(False))
        self.assertNotIn("market is closed", self.first_message(True))


class MonthlyRebalance(unittest.TestCase):
    def setUp(self):
        self.file = Path(tempfile.mkdtemp()) / "rebalance.json"
        self.now = datetime(2027, 1, 4, 10, 0, tzinfo=NY)
        self.usd, self.held, self.status = 118000.0, 0, "Filled"
        self.market = MagicMock(side_effect=lambda *a: self.status)
        ib = MagicMock()
        ib.openTrades.return_value = []
        client = MagicMock()
        client.get_account_value.return_value = 154000.0
        self.session = MagicMock(side_effect=lambda *a, **k: contextlib.nullcontext(ib))
        self.notify = MagicMock()
        for p in (patch.object(allocator, "REBALANCE_FILE", self.file),
                  patch.object(allocator, "now_ny", side_effect=lambda: self.now),
                  patch.object(allocator.broker, "trading_session", self.session),
                  patch.object(allocator, "_client", return_value=client),
                  patch.object(allocator, "_price", return_value=600.0),
                  patch.object(allocator, "_held", side_effect=lambda *a: (self.held, 600.0)),
                  patch.object(allocator, "_market", self.market),
                  patch.object(usd_cash, "usd_balance", side_effect=lambda ib: self.usd),
                  patch.object(safety, "STOP_FILE", self.file.parent / "STOP"),
                  patch.object(scheduler, "is_trading_day", return_value=True),
                  patch.object(scheduler, "is_market_open", return_value=True),
                  patch.object(scheduler, "load_config", return_value=CFG),
                  patch.object(scheduler, "stopped_on_purpose", return_value=False),
                  patch.object(scheduler, "_notify", self.notify)):
            p.start()
            self.addCleanup(p.stop)

    def next_day(self):
        self.now += timedelta(days=1)

    def test_january_starts_on_the_4th_because_the_1st_is_a_holiday(self):
        trigger = jobs(CFG["automation"])["rebalance"].trigger
        at, days = datetime(2027, 1, 1, 0, 0, tzinfo=NY), []
        for _ in range(5):
            at = trigger.get_next_fire_time(None, at)
            days.append(at.date())
            at += timedelta(seconds=1)
        self.assertEqual([d.day for d in days], [1, 4, 5, 6, 7])
        self.assertIsNone(market_hours._session(days[0]))
        self.assertIsNotNone(market_hours._session(days[1]))

    def test_buys_once_then_rests_until_next_month(self):
        scheduler.core_rebalance()
        self.market.assert_called_once()
        self.assertEqual(self.market.call_args.args[1:], ("VOO", "BUY", 128))
        self.next_day()
        scheduler.core_rebalance()
        self.assertEqual(self.session.call_count, 1)
        self.now = datetime(2027, 2, 1, 10, 0, tzinfo=NY)
        self.held = 128
        scheduler.core_rebalance()
        self.assertEqual((self.session.call_count, self.market.call_count), (2, 1))  # checked, on target

    def test_retries_after_too_few_dollars(self):
        self.usd = 500.0
        scheduler.core_rebalance()
        self.market.assert_not_called()
        self.assertIn("SKIPPED", self.notify.call_args.args[0])
        self.next_day()
        self.usd = 118000.0
        scheduler.core_rebalance()
        self.market.assert_called_once()

    def test_retries_after_gateway_outage(self):
        self.session.side_effect = ConnectionError("down")
        with self.assertLogs("app.scheduler"):
            scheduler.core_rebalance()
        self.assertFalse(allocator.rebalanced_this_month())

    def test_retries_after_rejected_order(self):
        self.status = "Inactive"
        scheduler.core_rebalance()
        self.assertIn("FAILED", self.notify.call_args.args[0])
        self.assertFalse(allocator.rebalanced_this_month())

    def test_kill_switch_keeps_it_due(self):
        safety.STOP_FILE.touch()
        scheduler.core_rebalance()
        self.session.assert_not_called()
        self.assertFalse(allocator.rebalanced_this_month())

    def test_unreadable_record_means_check_again(self):
        self.file.write_text("not json")
        self.assertFalse(allocator.rebalanced_this_month())


if __name__ == "__main__":
    unittest.main()
