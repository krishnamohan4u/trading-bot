import socket
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from app import heartbeat
from app.gateway_check import gateway_problem
from app.gateway_watchdog import Watchdog
from app.order_audit import audit_message, unexpected_orders

CFG = {"portfolio": {"core_spy_pct": 30, "core_symbol": "VOO", "idle_cash": "none"},
       "exits": {"protect_external_positions": False}}
REGISTRY = {"proposals": {"p1": {"symbol": "CSCO", "broker_order_id": 10, "broker_stop_order_id": 12,
                                 "broker_target_order_id": None}}}


def trade(sym, action, order_id, otype="STP", aux=0.0, lmt=0.0, qty=100, sec="STK"):
    return NS(contract=NS(symbol=sym, secType=sec),
              order=NS(orderId=order_id, action=action, orderType=otype, auxPrice=aux, lmtPrice=lmt,
                       totalQuantity=qty, tif="GTC"),
              orderStatus=NS(remaining=qty))


class OrderAudit(unittest.TestCase):
    def test_the_bots_own_orders_pass(self):
        trades = [trade("CSCO", "SELL", 12, aux=112.84, qty=151), trade("VOO", "BUY", 99, "LMT", lmt=600)]
        self.assertEqual(unexpected_orders(CFG, trades, REGISTRY, {"CSCO", "VOO"}), [])
        self.assertIn("all placed by the bot", audit_message([], 2))

    def test_leftover_stop_is_flagged(self):
        # The UNH case: a GTC stop from an older program, protection now off.
        found = unexpected_orders(CFG, [trade("UNH", "SELL", 7, aux=333.19, qty=104)], REGISTRY, {"UNH"})
        self.assertEqual(found, ["UNH SELL 104 STP at 333.19 GTC"])
        self.assertIn("WARNING: 1 open order", audit_message(found, 1))

    def test_same_id_on_another_stock_is_flagged(self):
        found = unexpected_orders(CFG, [trade("AAPL", "SELL", 12)], REGISTRY, {"AAPL"})
        self.assertEqual(len(found), 1)

    def test_protection_stops_allowed_only_when_protection_is_on(self):
        cfg = {**CFG, "exits": {"protect_external_positions": True}}
        self.assertEqual(unexpected_orders(cfg, [trade("UNH", "SELL", 7)], REGISTRY, {"UNH"}), [])
        # ...but an extra SELL on a stock the bot manages is still flagged
        self.assertEqual(len(unexpected_orders(cfg, [trade("CSCO", "SELL", 55)], REGISTRY, {"CSCO"})), 1)

    def test_options_and_manual_buys_are_flagged(self):
        trades = [trade("SPY", "SELL", 3, sec="OPT"), trade("TSLA", "BUY", 0, "LMT", lmt=300)]
        self.assertEqual(len(unexpected_orders(CFG, trades, REGISTRY, set())), 2)


class Heartbeat(unittest.TestCase):
    def test_url_must_be_set_and_https(self):
        with patch.dict("os.environ", {"HEALTHCHECK_URL": ""}):
            self.assertIsNone(heartbeat.heartbeat_url())
        with patch.dict("os.environ", {"HEALTHCHECK_URL": "http://hc-ping.com/abc"}):
            self.assertIsNone(heartbeat.heartbeat_url())
        good = "https://hc-ping.com/0b9f6a2e-1111-2222-3333-444455556666"
        with patch.dict("os.environ", {"HEALTHCHECK_URL": good}):
            self.assertEqual(heartbeat.heartbeat_url(), good)

    def test_ping_only_when_the_gateway_really_answers(self):
        for problem, sent in (("not answering (TimeoutError)", False), (None, True)):
            with patch("app.heartbeat.gateway_problem", return_value=problem), \
                 patch("app.heartbeat.requests.get") as get:
                self.assertEqual(heartbeat.beat("https://hc-ping.com/abcdefgh", "h", 1, 62), sent)
                self.assertEqual(get.called, sent)


class FrozenGateway(unittest.TestCase):
    def test_open_port_that_never_answers_is_a_problem(self):
        """The 2026-12-18 freeze: the port accepts connections, nothing replies."""
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(5)
        try:
            self.assertIn("not answering", gateway_problem("127.0.0.1", server.getsockname()[1], 61, timeout=1))
        finally:
            server.close()


class WatchdogTest(unittest.TestCase):
    def setUp(self):
        self.now, self.problem, self.service = 0.0, None, "active"
        self.restarted, self.messages = [], []
        self.dog = Watchdog(lambda: self.problem, lambda: self.service,
                            lambda: self.restarted.append(self.now / 60) or True,
                            self.messages.append, clock=lambda: self.now)

    def run_minutes(self, minutes):
        for _ in range(minutes // 2):
            self.now += 120
            self.dog.step()

    def test_short_outage_is_left_alone(self):
        self.problem = "not answering"
        self.run_minutes(8)
        self.problem = None
        self.run_minutes(4)
        self.assertEqual((self.restarted, self.messages), ([], []))

    def test_freeze_restarts_then_reports_recovery(self):
        self.problem = "not answering"
        self.run_minutes(12)
        self.assertEqual(len(self.restarted), 1)
        self.problem = None
        self.run_minutes(2)
        self.assertIn("working again", self.messages[-1])

    def test_restarts_back_off(self):
        self.problem = "not connected to IBKR"
        self.run_minutes(240)
        gaps = [b - a for a, b in zip(self.restarted, self.restarted[1:])]
        self.assertGreaterEqual(gaps[0], 15)
        self.assertGreaterEqual(gaps[1], 30)
        self.assertTrue(all(g >= 60 for g in gaps[2:]))

    def test_gateway_stopped_by_the_user_stays_stopped(self):
        self.problem, self.service = "not answering", "inactive"
        self.run_minutes(60)
        self.assertEqual(self.restarted, [])


if __name__ == "__main__":
    unittest.main()
