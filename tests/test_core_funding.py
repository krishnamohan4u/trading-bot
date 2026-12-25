"""Selling part of the core holding (VOO) to pay for a trade."""
import contextlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import allocator, usd_cash
from app.allocator_symbols import core_floor_pct
from tests.test_usd_cash import fake_ib, trade

EQUITY, VOO = 100_000.0, 500.0


def cfg(low=40, idle="none"):
    return {"portfolio": {"core_spy_pct": 50, "core_min_pct": low, "core_symbol": "VOO", "idle_cash": idle,
                          "cash_symbol": "BIL", "cash_buffer_pct": 3.0, "rebalance_band_pct": 2.0},
            "broker": {"host": "x", "port": 4002, "client_id": 1}}


class Base(unittest.TestCase):
    def setUp(self):
        self.file = Path(tempfile.mkdtemp()) / "rebalance.json"

    def run_with(self, fn, cash, held, trades=(), is_open=True, status="Filled"):
        ib = fake_ib(trades, held)
        with patch.object(allocator, "_client") as c, patch.object(usd_cash, "usd_balance", return_value=cash), \
                patch.object(allocator, "_market", return_value=status) as market, \
                patch.object(allocator, "is_market_open", return_value=is_open), \
                patch.object(allocator, "REBALANCE_FILE", self.file), \
                patch.object(allocator.broker, "trading_session", return_value=contextlib.nullcontext(ib)):
            c.return_value.get_account_value.return_value = EQUITY
            try:
                result = fn(ib)
            except usd_cash.InsufficientUSD as exc:
                result = exc
        return result, [call.args[1:] for call in market.call_args_list]


class PayForTrade(Base):
    def pay(self, needed, cash, voo=100, conf=None, held=None, **kw):
        return self.run_with(lambda ib: allocator.raise_cash(ib, conf or cfg(), needed), cash,
                             {"VOO": (voo, VOO), **(held or {})}, **kw)

    def test_sells_just_enough(self):
        note, sold = self.pay(12_000, 8_000)
        (sym, side, qty), = sold
        self.assertEqual((sym, side), ("VOO", "SELL"))
        self.assertGreaterEqual(8_000 + qty * VOO, 12_000 * usd_cash.SAFETY_FACTOR)
        self.assertLess(qty, 10)
        self.assertIn("VOO", note)

    def test_cash_first(self):
        self.assertEqual(self.pay(12_000, 20_000), (None, []))

    def test_never_below_the_floor(self):  # 50% held, floor 40%: at most 20 shares (10,000 USD)
        result, sold = self.pay(12_000, 1_000)
        self.assertIsInstance(result, usd_cash.InsufficientUSD)
        self.assertIn("40%", str(result))
        self.assertEqual(sold, [])

    def test_off_by_default(self):
        for low in (0, None, 50, 60):
            result, sold = self.pay(12_000, 8_000, conf=cfg(low))
            self.assertIsInstance(result, usd_cash.InsufficientUSD)
            self.assertEqual(sold, [])
        self.assertIsNone(core_floor_pct({"core_spy_pct": 50}))

    def test_not_while_the_market_is_closed(self):
        result, sold = self.pay(12_000, 8_000, is_open=False)
        self.assertIn("market is open", str(result))
        self.assertEqual(sold, [])

    def test_tbills_go_first_then_core(self):
        _, sold = self.pay(12_000, 1_000, conf=cfg(idle="tbills"), held={"BIL": (50, 100.0)})
        self.assertEqual(sold[0], ("BIL", "SELL", 50))
        self.assertEqual(sold[1][:2], ("VOO", "SELL"))
        _, sold = self.pay(4_000, 1_000, conf=cfg(idle="tbills"), held={"BIL": (50, 100.0)})
        self.assertEqual([s[0] for s in sold], ["BIL"])

    def test_shares_already_being_sold_are_not_sold_twice(self):
        pending = [trade("VOO", "SELL", 15, kind="MKT")]
        _, sold = self.pay(9_500, 1_000, trades=pending)  # 7,500 coming in, 5 more shares allowed
        self.assertEqual(len(sold), 1)
        self.assertLessEqual(sold[0][2], 5)
        result, sold = self.pay(12_000, 1_000, trades=pending)
        self.assertIsInstance(result, usd_cash.InsufficientUSD)
        self.assertEqual(sold, [])

    def test_rejected_sale_blocks_the_trade(self):
        result, _ = self.pay(12_000, 8_000, status="Inactive")
        self.assertIsInstance(result, usd_cash.InsufficientUSD)


class BuyBack(Base):
    def rebalance(self, cash, voo, conf=None, **kw):
        return self.run_with(lambda ib: allocator.rebalance_core(conf or cfg()), cash, {"VOO": (voo, VOO)}, **kw)

    def test_buys_back_only_what_spare_cash_allows(self):
        msg, orders = self.rebalance(5_100, 80)
        self.assertEqual(orders, [("VOO", "BUY", 10)])
        self.assertIn("from 40.0% to 45%", msg)
        self.assertTrue(self.file.exists())

    def test_no_spare_cash_is_done_for_the_month_and_sells_nothing(self):
        msg, orders = self.rebalance(100, 80)
        self.assertEqual(orders, [])
        self.assertIn("no spare cash", msg)
        self.assertTrue(self.file.exists())

    def test_full_buy_with_enough_cash(self):
        self.assertEqual(self.rebalance(30_000, 80)[1], [("VOO", "BUY", 20)])

    def test_without_the_setting_it_still_skips(self):
        msg, orders = self.rebalance(5_100, 80, conf=cfg(0))
        self.assertIn("SKIPPED", msg)
        self.assertEqual(orders, [])
        self.assertFalse(self.file.exists())


if __name__ == "__main__":
    unittest.main()
