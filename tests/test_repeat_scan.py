import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

from app import proposal_store as store, proposals_runner as runner, safety, scheduler

CFG = {"execution_mode": "PAPER_APPROVAL_REQUIRED", "automation": {"scan_every_minutes": 15},
       "broker": {"host": "x", "port": 1, "client_id": 1}, "telegram": {"bot_token": "", "chat_id": ""},
       "strategy": {"name": "turtle_v1", "params": {"market_filter": False}},
       "risk": {"max_position_value_pct": 12.0}}


def proposal(symbol):
    return {"id": f"id-{symbol}", "symbol": symbol, "side": "BUY", "entry_price": 100.0, "stop_price": 95.0,
            "size": 10, "risk_usd": 50.0, "risk_pct": 0.1, "rank_score": 1.0}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for p in (patch.object(store, "PROPOSALS_FILE", self.tmp / "p.json"),
                  patch.object(safety, "STOP_FILE", self.tmp / "STOP"),
                  patch.object(runner, "append_audit_entry")):
            p.start()
            self.addCleanup(p.stop)


class ScanTimes(unittest.TestCase):
    def test_every_15_minutes_until_1530(self):
        times = scheduler.scan_times("09:45", 15)
        self.assertEqual((times[0], times[1], times[-1], len(times)), ((9, 45), (10, 0), (15, 30), 24))

    def test_zero_is_once_a_day_and_too_fast_is_refused(self):
        self.assertEqual(scheduler.scan_times("09:45", 0), [(9, 45)])
        with self.assertRaises(ValueError):
            scheduler.scan_times("09:45", 1)

    def test_scheduler_runs_the_next_scan_15_minutes_later(self):
        with patch.object(scheduler, "load_config", return_value=CFG):
            trigger = scheduler.build_scheduler().get_job("scan").trigger
        at = datetime(2026, 12, 14, 9, 0, tzinfo=scheduler.NY)
        seen = []
        for _ in range(25):
            at = trigger.get_next_fire_time(None, at)
            seen.append(at.strftime("%a %H:%M"))
            at += timedelta(seconds=1)
        self.assertEqual((seen[0], seen[1], seen[23], seen[24]),
                         ("Mon 09:45", "Mon 10:00", "Mon 15:30", "Tue 09:45"))


class SkipRules(Base):
    def test_proposed_today_uses_new_york_day_and_any_status(self):
        now = datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc)  # still Dec 14 in New York
        reg = {"proposals": {
            "a": {"symbol": "aapl", "status": "REJECTED", "created_at_utc": "2026-12-14T15:00:00+00:00"},
            "b": {"symbol": "MSFT", "status": "EXPIRED", "created_at_utc": "2026-12-13T15:00:00+00:00"}}}
        self.assertEqual(runner.proposed_today(reg, now), {"AAPL"})

    def run_scan(self, scheduled, held=()):
        client = MagicMock()
        client.get_account_value.return_value = 154000.0
        client.occupied_symbols.return_value = set(held)
        with patch.object(runner, "load_config", return_value=CFG), \
                patch.object(runner, "IBClient", return_value=client), \
                patch.object(runner, "live_watchlist", return_value=["AAPL", "MSFT"]), \
                patch.object(runner, "market_context", return_value={}), \
                patch.object(runner, "_indicators", return_value={"current_price": 100.0, "atr_14": 2.0}), \
                patch.object(runner, "get_strategy", return_value=NS(
                    name="t", signal=lambda *a: (True, "55-day breakout"), score=lambda i: 1.0)), \
                patch.object(runner, "earnings_status", return_value=("PASS", "ok")):
            return runner.run_proposals_loop(scheduled=scheduled)

    def test_repeat_scans_offer_each_stock_once_but_generate_offers_again(self):
        self.assertEqual(self.run_scan(True, held={"MSFT"}), 1)
        self.assertEqual(self.run_scan(True, held={"MSFT"}), 0)
        self.assertEqual(self.run_scan(True), 1)   # MSFT sold: not offered yet today
        self.assertEqual(self.run_scan(False), 2)  # /generate offers undecided stocks again

    def test_generate_never_offers_a_stock_already_on_order(self):
        self.assertEqual(self.run_scan(False, held={"MSFT"}), 1)
        self.assertEqual({p["symbol"] for p in store.load_registry()["proposals"].values()}, {"AAPL"})


class OpenOrders(unittest.TestCase):
    def test_orders_from_other_connections_are_seen(self):
        from app.ib_client import IBClient
        client = IBClient("x", 1, 11)
        client.ib = MagicMock()
        client.ib.positions.return_value = []
        client.ib.openTrades.return_value = []

        def fetch():
            client.ib.openTrades.return_value = [NS(contract=NS(symbol="CSCO"))]

        client.ib.reqAllOpenOrders.side_effect = fetch
        self.assertTrue(client.has_open_order("CSCO"))
        self.assertEqual(client.occupied_symbols(), {"CSCO"})


class SecondApproval(Base):
    def test_second_approval_is_blocked_while_the_first_order_works(self):
        limits = {"max_approved_proposals": 5, "max_total_approved_risk_pct": 10, "block_duplicate_symbols": True}
        store.save_proposal({**proposal("CSCO"), "id": "first"}, 30)
        store.decide_proposal("first", "APPROVED", 1, "u", limits, 250000)
        store.mark_proposal_as_staged("first", 1)
        for status in ("PAPER_ORDER_SUBMITTED", "PAPER_ORDER_FILLED"):
            store.mark_proposal_transmitted("first", 1)
            store.update_proposal_fields("first", execution_status=status)
            store.save_proposal({**proposal("CSCO"), "id": status}, 30)
            result = store.decide_proposal(status, "APPROVED", 1, "u", limits, 250000)
            self.assertEqual(result[0], "BLOCKED_BY_RISK_GATE")


class ScheduledScan(Base):
    def setUp(self):
        super().setUp()
        self.notify, self.loop = MagicMock(), MagicMock(return_value=0)
        self.open = MagicMock(return_value=True)
        for p in (patch.object(scheduler, "_notify", self.notify), patch.object(scheduler, "_first_scan_day", None),
                  patch.object(scheduler, "is_trading_day", return_value=True),
                  patch.object(scheduler, "is_market_open", self.open),
                  patch.object(scheduler, "load_config", return_value=CFG),
                  patch.object(runner, "run_proposals_loop", self.loop)):
            p.start()
            self.addCleanup(p.stop)

    def test_only_the_first_empty_scan_sends_a_message(self):
        for _ in range(3):
            scheduler.daily_scan()
        self.assertEqual((self.loop.call_count, self.notify.call_count), (3, 1))
        self.loop.assert_called_with(scheduled=True, quiet=True)

    def test_next_day_reports_again(self):
        for day in (14, 15):
            with patch.object(scheduler, "now_ny", return_value=datetime(2026, 12, day, 9, 45)):
                scheduler.daily_scan()
        self.assertEqual(self.notify.call_count, 2)

    def test_kill_switch_blocks_every_scan_with_one_message(self):
        safety.STOP_FILE.touch()
        scheduler.daily_scan()
        scheduler.daily_scan()
        self.loop.assert_not_called()
        self.notify.assert_called_once()

    def test_no_repeat_scan_in_the_last_half_hour(self):
        scheduler.daily_scan()
        self.open.return_value = False
        scheduler.daily_scan()
        self.assertEqual(self.loop.call_count, 1)

    def test_gateway_outage_is_reported_once(self):
        self.loop.side_effect = ConnectionError("down")
        with self.assertLogs("app.scheduler"):
            scheduler.daily_scan()
            scheduler.daily_scan()
        self.notify.assert_called_once()


class RegistryThreads(Base):
    def test_simultaneous_changes_are_all_kept(self):
        for i in range(5):
            store.save_proposal({**proposal(f"A{i}"), "id": f"a{i}"}, 30)
        jobs = [lambda i=i: store.decide_proposal(f"a{i}", "REJECTED", 1, "u") for i in range(5)]
        jobs += [lambda i=i: store.save_proposal({**proposal(f"B{i}"), "id": f"b{i}"}, 30) for i in range(5)]
        threads = [threading.Thread(target=j) for j in jobs]
        [t.start() for t in threads]
        [t.join() for t in threads]
        saved = store.load_registry()["proposals"]
        self.assertEqual(len(saved), 10)
        self.assertTrue(all(saved[f"a{i}"]["status"] == "REJECTED" for i in range(5)))


if __name__ == "__main__":
    unittest.main()


class LateScan(unittest.TestCase):
    def test_once_a_day_at_1540(self):
        from app.scheduler import scan_times
        self.assertEqual(scan_times("15:40", 0), [(15, 40)])

    def test_skipped_when_the_market_closed_early(self):
        from unittest.mock import patch
        import app.scheduler as sch
        sch._first_scan_day = None
        with patch.object(sch, "is_trading_day", return_value=True), \
             patch.object(sch, "is_market_open", return_value=False), \
             patch.object(sch, "_notify") as notify, \
             patch("app.proposals_runner.run_proposals_loop") as run:
            sch.daily_scan()
        run.assert_not_called()
        self.assertIn("early close", notify.call_args.args[0])
