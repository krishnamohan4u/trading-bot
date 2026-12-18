import unittest
from unittest.mock import patch

import app.scheduler as sch
from app import gateway_control as gw, heartbeat
from app.execution import TRADING_LOCK
from app.gateway_watchdog import Watchdog

CFG = {"broker": {"host": "h", "port": 4002, "client_id": 1}}


class StopStart(unittest.TestCase):
    def test_stop(self):
        with patch.object(gw, "service_state", return_value="active"), \
             patch.object(gw, "_systemctl", return_value=True) as ctl:
            self.assertIn("stopped", gw.stop_gateway())
        ctl.assert_called_once_with("stop")
        self.assertFalse(TRADING_LOCK.locked())

    def test_stop_waits_for_an_order_in_progress(self):
        with patch.object(gw, "service_state", return_value="active"), patch.object(gw, "_systemctl") as ctl, \
             patch("app.execution.TRADING_LOCK") as lock:
            lock.acquire.return_value = False
            self.assertIn("Not stopped", gw.stop_gateway())
        ctl.assert_not_called()

    def test_start_reports_only_when_it_really_answers(self):
        with patch.object(gw, "service_state", return_value="inactive"), \
             patch.object(gw, "_systemctl", return_value=True) as ctl, \
             patch.object(gw, "_problem", side_effect=["not answering", None]):
            self.assertIn("logged in again", gw.start_gateway(CFG, sleep=lambda s: None))
        ctl.assert_called_once_with("restart")

    def test_start_gives_up_with_advice(self):
        ticks = iter(range(0, 10_000, 60))
        with patch.object(gw, "service_state", return_value="inactive"), \
             patch.object(gw, "_systemctl", return_value=True), patch.object(gw, "_problem", return_value="not answering"):
            text = gw.start_gateway(CFG, sleep=lambda s: None, clock=lambda: next(ticks))
        self.assertIn("logged out elsewhere", text)

    def test_start_leaves_a_working_gateway_alone(self):
        with patch.object(gw, "service_state", return_value="active"), patch.object(gw, "_problem", return_value=None), \
             patch.object(gw, "_systemctl") as ctl:
            self.assertIn("already running", gw.start_gateway(CFG))
        ctl.assert_not_called()

    def test_without_systemd(self):
        with patch("app.gateway_control.subprocess.run", side_effect=FileNotFoundError):
            self.assertEqual(gw.status_text(CFG), gw.NOT_HERE)
            self.assertFalse(gw.stopped_on_purpose())


class WhileStopped(unittest.TestCase):
    def setUp(self):
        sch._stopped_reminder_at = None
        for p in (patch.object(sch, "is_trading_day", return_value=True),
                  patch.object(sch, "is_market_open", return_value=True),
                  patch.object(sch, "stopped_on_purpose", return_value=True)):
            p.start(); self.addCleanup(p.stop)
        n = patch.object(sch, "_notify"); self.notify = n.start(); self.addCleanup(n.stop)
        self.addCleanup(setattr, sch, "_stopped_reminder_at", None)

    def test_no_down_alarm_but_hourly_reminder(self):
        with patch("app.exit_monitor.run_exit_monitor") as run, patch.object(sch.time, "time") as clock:
            for minute in range(0, 125, 5):
                clock.return_value = 1_000_000 + minute * 60
                sch.exit_monitor()
        run.assert_not_called()
        self.assertEqual(self.notify.call_count, 2)
        self.assertIn("/gateway_start", self.notify.call_args.args[0])

    def test_reminder_before_the_scan_and_plain_skip_message(self):
        sch.gateway_reminder()
        self.assertIn("20 minutes", self.notify.call_args.args[0])

        @sch._job("core rebalance")
        def boom():
            raise ConnectionError("refused")
        boom()
        self.assertIn("Skipped: core rebalance", self.notify.call_args.args[0])

    def test_outside_alert_stays_quiet(self):
        with patch.object(heartbeat, "stopped_on_purpose", return_value=True), \
             patch("app.heartbeat.requests.get") as get:
            self.assertTrue(heartbeat.beat("https://hc-ping.com/abcdefgh", "h", 1, 62))
        get.assert_called_once()

    def test_watchdog_rechecks_before_restarting(self):
        states, restarted = iter(["active", "inactive"]), []
        dog = Watchdog(lambda: "not answering", lambda: next(states), lambda: restarted.append(1) or True,
                       lambda t: None, clock=lambda: 10_000)
        dog.down_since, dog.next_restart = 0, 600
        dog.step()
        self.assertEqual(restarted, [])


class Commands(unittest.TestCase):
    def test_commands_are_wired(self):
        from app import telegram_listener as tl
        for cmd in ("/gateway", "/gateway_stop", "/gateway_start"):
            with patch.object(tl, "run_in_thread") as run, patch.object(tl, "send_telegram_message"):
                self.assertTrue(tl.handle_simple_command(cmd, "t", "1"))
                run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
