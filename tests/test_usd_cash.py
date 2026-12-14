import contextlib
import unittest
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

from app import allocator, execution, usd_cash

CFG = {"portfolio": {"core_spy_pct": 30, "core_symbol": "VOO", "idle_cash": "none",
                     "cash_symbol": "BIL", "cash_buffer_pct": 3.0, "rebalance_band_pct": 2.0},
       "broker": {"host": "x", "port": 4002, "client_id": 1}}
TBILLS = {**CFG, "portfolio": {**CFG["portfolio"], "idle_cash": "tbills"}}


def row(tag, currency, value):
    return NS(tag=tag, currency=currency, value=value)


def trade(sym, action, qty, limit=0.0, kind="LMT", status="Submitted", filled=0):
    return NS(contract=NS(symbol=sym), order=NS(action=action, totalQuantity=qty, lmtPrice=limit, orderType=kind),
              orderStatus=NS(status=status, filled=filled))


def fake_ib(trades=(), held=None):
    ib = MagicMock()
    ib.openTrades.return_value = list(trades)
    ib.portfolio.return_value = [NS(contract=NS(symbol=s), position=q, marketPrice=p)
                                 for s, (q, p) in (held or {}).items()]
    return ib


class LedgerRows(unittest.TestCase):
    def test_borrowed_dollars_are_negative_despite_large_cad(self):
        rows = [row("TotalCashValue", "CAD", "170497.76"), row("$LEDGER-CashBalance", "BASE", "170497.76"),
                row("$LEDGER-CashBalance", "CAD", "250743.52"), row("$LEDGER-CashBalance", "USD", "-55776.27")]
        self.assertAlmostEqual(usd_cash.usd_from_rows(rows), -55776.27)

    def test_no_usd_line_is_zero_not_the_cad_amount(self):
        self.assertEqual(usd_cash.usd_from_rows([row("CashBalance", "CAD", "5000")]), 0.0)

    def test_missing_or_unreadable_ledger_refuses(self):
        for rows in ([], [row("TotalCashValue", "CAD", "1")], [row("CashBalance", "USD", "nan")],
                     [row("CashBalance", "USD", "")]):
            with self.assertRaises(usd_cash.CashUnavailable):
                usd_cash.usd_from_rows(rows)

    def test_fresh_ledger_row_beats_older_row(self):
        rows = [row("$LEDGER-CashBalance", "USD", "10"), row("CashBalance", "USD", "999")]
        self.assertEqual(usd_cash.usd_from_rows(rows), 10)


class OpenOrders(unittest.TestCase):
    def test_counts_remaining_buys_and_prices_market_orders(self):
        trades = [trade("AAPL", "BUY", 10, 100, filled=4), trade("VOO", "BUY", 2, 1.7e308, "MKT"),
                  trade("MSFT", "BUY", 5, 50, status="Cancelled"), trade("UNH", "SELL", 9, 300)]
        self.assertEqual(usd_cash.open_buys_usd(trades, lambda s: 500.0), 600 + 1000)
        self.assertEqual(usd_cash.open_buys_usd(trades, lambda s: 500.0, exclude="AAPL"), 1000)


class Funding(unittest.TestCase):
    def test_enough_dollars(self):
        self.assertEqual(usd_cash.plan_funding(1000, 2000), usd_cash.Funding(True))

    def test_tbills_cover_the_gap_only_when_there_are_enough(self):
        plan = usd_cash.plan_funding(1000, 100, 50, 91.0)
        self.assertTrue(plan.ok)
        self.assertGreaterEqual(100 + plan.sell_qty * 91.0, 1000)
        self.assertFalse(usd_cash.plan_funding(10000, 100, 50, 91.0).ok)


class BuyingPaths(unittest.TestCase):
    def run_raise(self, cfg, cash, needed, trades=(), held=None):
        ib = fake_ib(trades, held)
        with patch.object(allocator, "_client") as c, patch.object(usd_cash, "usd_balance", return_value=cash), \
                patch.object(allocator, "_market", return_value="Filled") as market:
            c.return_value.get_account_value.return_value = 154000.0
            try:
                return allocator.raise_cash(ib, cfg, needed), market
            except usd_cash.InsufficientUSD as exc:
                return exc, market

    def test_refuses_without_dollars_and_sells_nothing(self):
        result, market = self.run_raise(TBILLS, -55776, 18000, held={"BIL": (10, 91.0)})
        self.assertIsInstance(result, usd_cash.InsufficientUSD)
        market.assert_not_called()

    def test_refuses_when_sweep_is_off(self):
        self.assertIsInstance(self.run_raise(CFG, 100, 18000)[0], usd_cash.InsufficientUSD)

    def test_open_orders_use_up_the_cash(self):
        self.assertIsNone(self.run_raise(CFG, 20000, 18000)[0])
        result, _ = self.run_raise(CFG, 20000, 18000, [trade("AAPL", "BUY", 50, 100)])
        self.assertIsInstance(result, usd_cash.InsufficientUSD)

    def test_sells_tbills_and_does_not_sell_the_same_shares_twice(self):
        result, market = self.run_raise(TBILLS, 1000, 9000, held={"BIL": (200, 91.0)})
        self.assertIn("Sold", result)
        market.assert_called_once()
        pending = [trade("BIL", "SELL", 200, kind="MKT")]
        result, market = self.run_raise(TBILLS, 0, 19000, pending, {"BIL": (200, 91.0)})
        self.assertIsInstance(result, usd_cash.InsufficientUSD)
        market.assert_not_called()

    def test_rebalance_is_skipped_and_reported(self):
        ib, notify = fake_ib(held={"VOO": (1, 600.0)}), MagicMock()
        with patch.object(allocator.broker, "trading_session", return_value=contextlib.nullcontext(ib)), \
                patch.object(allocator, "_client") as c, patch.object(usd_cash, "usd_balance", return_value=500.0), \
                patch.object(allocator, "_market") as market:
            c.return_value.get_account_value.return_value = 154000.0
            msg = allocator.rebalance_core(CFG, notify)
        self.assertIn("SKIPPED", msg)
        notify.assert_called_once()
        market.assert_not_called()

    def test_sweep_ignores_cad(self):
        ib = fake_ib(held={"BIL": (0, 91.0)})
        with patch.object(allocator.broker, "trading_session", return_value=contextlib.nullcontext(ib)), \
                patch.object(allocator, "_client") as c, patch.object(usd_cash, "usd_balance", return_value=0.73), \
                patch.object(allocator, "_price", return_value=91.0), patch.object(allocator, "_market") as market:
            c.return_value.get_account_value.return_value = 154000.0
            allocator.sweep_cash(TBILLS)
        market.assert_not_called()

    def test_approved_trade_is_blocked_before_any_order(self):
        proposal = {"symbol": "AAPL", "status": "APPROVED", "execution_status": "PAPER_CONFIRMATION_RECORDED",
                    "entry_price": 200, "stop_price": 190, "size": 90}
        with patch.object(execution, "load_registry", return_value={"proposals": {"p": proposal}}), \
                patch.object(execution, "run_paper_preflight", return_value={"passed": True}), \
                patch.object(execution, "save_paper_preflight_result"), \
                patch.object(execution, "mark_proposal_as_staged") as staged, \
                patch.object(execution, "cancel_approved_proposal") as released, \
                patch.object(execution.broker, "trading_session", return_value=contextlib.nullcontext(fake_ib())), \
                patch.object(execution.broker, "place_bracket") as place, \
                patch.object(allocator, "raise_cash", side_effect=usd_cash.InsufficientUSD("Not enough US dollars")):
            result = execution.approve_and_execute("p", CFG, 1, "me")
        self.assertEqual(result.status, "BLOCKED")
        self.assertIn("Not enough US dollars", result.message())
        released.assert_called_once()
        staged.assert_not_called()
        place.assert_not_called()

    def test_stage_check_fails_closed(self):
        with patch.object(allocator.broker, "trading_session", side_effect=ConnectionError("down")), \
                self.assertLogs("app.allocator", "ERROR"):
            self.assertIn("down", allocator.purchase_block_reason(CFG, 100))


class LedgerRequest(unittest.TestCase):
    def test_request_and_timeout_with_real_library(self):
        from ib_insync import IB
        execution._ensure_event_loop()
        for answers in (True, False):
            ib = IB()
            ib.wrapper.accounts = ["DU1"]
            ib.client.getReqId = lambda: 7
            ib.client.cancelAccountUpdatesMulti = MagicMock()

            def request(req_id, account, model, ledger):
                self.assertTrue(ledger)
                if answers:
                    ib.wrapper.accountUpdateMulti(req_id, account, "", "$LEDGER-CashBalance", "118493.40", "USD")
                    ib.wrapper.accountUpdateMultiEnd(req_id)

            ib.client.reqAccountUpdatesMulti = request
            with patch.object(usd_cash, "LEDGER_TIMEOUT", 0.05), \
                    patch.object(IB, "managedAccounts", return_value=["DU1"]):
                if answers:
                    self.assertAlmostEqual(usd_cash.usd_balance(ib), 118493.40)
                else:
                    with self.assertRaises(usd_cash.CashUnavailable):
                        usd_cash.usd_balance(ib)
            ib.client.cancelAccountUpdatesMulti.assert_called_once_with(7)


if __name__ == "__main__":
    unittest.main()
