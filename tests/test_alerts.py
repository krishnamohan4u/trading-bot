import socket
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from app import heartbeat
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

    def test_no_ping_when_gateway_is_down(self):
        free = socket.socket(); free.bind(("127.0.0.1", 0)); port = free.getsockname()[1]; free.close()
        with patch("app.heartbeat.requests.get") as get:
            self.assertFalse(heartbeat.beat("https://hc-ping.com/x" * 2, "127.0.0.1", port))
            get.assert_not_called()

    def test_ping_when_gateway_answers(self):
        server = socket.socket(); server.bind(("127.0.0.1", 0)); server.listen(1)
        try:
            with patch("app.heartbeat.requests.get") as get:
                self.assertTrue(heartbeat.beat("https://hc-ping.com/abc", "127.0.0.1", server.getsockname()[1]))
                get.assert_called_once()
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
