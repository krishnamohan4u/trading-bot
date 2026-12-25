import contextlib
import math
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

from app import allocator, covered_calls as cc, option_positions as op, order_audit, reports, stats, usd_cash
from app.market_hours import NY

TODAY, EXPIRY, SPOT, EQUITY = date(2027, 1, 4), "20270205", 680.0, 154_000.0
CFG = {"portfolio": {"core_spy_pct": 50, "core_min_pct": 40, "core_symbol": "VOO", "idle_cash": "none",
                     "cash_symbol": "BIL", "cash_buffer_pct": 3.0, "rebalance_band_pct": 2.0},
       "covered_calls": {"enabled": True}, "broker": {"host": "x", "port": 4002, "client_id": 1}}


def call(strike=715.0, expiry=EXPIRY, sym="VOO"):
    return NS(symbol=sym, secType="OPT", right="C", strike=strike, multiplier="100", conId=int(strike),
              lastTradeDateOrContractMonth=expiry, exchange="", tradingClass=sym)


def stock(sym="VOO"):
    return NS(symbol=sym, secType="STK", conId=1)


def order(contract, action, qty=1, price=2.0, kind="LMT", status="Submitted"):
    return NS(contract=contract, order=NS(action=action, totalQuantity=qty, lmtPrice=price, orderType=kind, orderId=7,
                                          auxPrice=0, tif="DAY"),
              orderStatus=NS(status=status, filled=0, remaining=qty))


def ticker(contract, bid, ask):
    return NS(contract=contract, bid=bid, ask=ask)


def market_price(strike, days=32, vol=0.14):
    return cc._call(SPOT, strike, days / 365, vol)[0]


class FakeIB(MagicMock):
    def setup(self, shares=113, short=(), trades=()):
        items = [NS(contract=c, position=-n, marketPrice=2.0, marketValue=-200.0 * n) for c, n in short]
        if shares:
            items.append(NS(contract=stock(), position=shares, marketPrice=SPOT, marketValue=shares * SPOT))
        self.portfolio.return_value = items  # the option comes first, as it may at IBKR
        self.positions.return_value = items
        self.openTrades.return_value = list(trades)
        self.reqSecDefOptParams.return_value = [
            NS(exchange="SMART", tradingClass="VOO", multiplier="100",
               expirations=["20270108", "20270129", EXPIRY, "20270319"], strikes=[float(k) for k in range(600, 800, 5)])]
        self.qualifyContracts.side_effect = lambda *cs: [setattr(c, "conId", 9) or c for c in cs]
        self.reqTickers.side_effect = lambda *cs: [
            ticker(c, market_price(c.strike) - 0.05, market_price(c.strike) + 0.05) for c in cs]
        return self


class Base(unittest.TestCase):
    def run_calls(self, ib, today=TODAY, cfg=CFG, cash=50_000.0, status="Submitted", is_open=True, **kw):
        ib.placeOrder.side_effect = lambda c, o: NS(contract=c, order=o, orderStatus=NS(status=status))
        client = MagicMock()
        client.get_account_value.return_value = EQUITY
        self.notes = []
        with patch.object(cc.broker, "trading_session", return_value=contextlib.nullcontext(ib)), \
                patch.object(cc.broker, "stock", return_value=stock()), \
                patch.object(allocator, "_client", return_value=client), \
                patch.object(usd_cash, "usd_balance", return_value=cash), \
                patch.object(cc, "is_market_open", return_value=is_open), \
                patch.object(cc, "now_ny", return_value=datetime(today.year, today.month, today.day, 10, 30, tzinfo=NY)):
            result = cc.manage_calls(cfg, self.notes.append, **kw)
        return result, [(c.args[0], c.args[1]) for c in ib.placeOrder.call_args_list]


class Maths(unittest.TestCase):
    def test_delta_is_recovered_from_the_price(self):
        price, delta = cc._call(680, 715, 30 / 365, 0.15)
        self.assertAlmostEqual(cc.implied_delta(price, 680, 715, 30 / 365), delta, places=4)
        self.assertIsNone(cc.implied_delta(0.0, 680, 715, 30 / 365))
        self.assertIsNone(cc.implied_delta(700, 680, 715, 30 / 365))

    def test_ticks(self):
        self.assertEqual([cc.to_tick(x) for x in (2.13, 2.15, 3.19)], [2.10, 2.15, 3.10])
        self.assertEqual([cc.to_tick(x, up=True) for x in (2.11, 2.15, 3.11)], [2.15, 2.15, 3.20])

    def test_expiry_closest_to_a_month(self):
        c = cc.calls_cfg(CFG)
        self.assertEqual(cc.pick_expiry(["20270108", "20270129", EXPIRY, "20270319"], TODAY, c), EXPIRY)
        self.assertIsNone(cc.pick_expiry(["20270108", "20270319"], TODAY, c))


class Selling(Base):
    def test_sells_one_call_near_the_wanted_delta(self):
        result, orders = self.run_calls(FakeIB().setup())
        (contract, o), = orders
        self.assertEqual((o.action, o.totalQuantity, o.orderType, o.tif), ("SELL", 1, "LMT", "DAY"))
        self.assertEqual((contract.right, contract.lastTradeDateOrContractMonth), ("C", EXPIRY))
        self.assertGreater(contract.strike, SPOT)
        self.assertAlmostEqual(cc._call(SPOT, contract.strike, 32 / 365, 0.14)[1], 0.10, delta=0.03)
        self.assertLessEqual(o.lmtPrice, market_price(contract.strike) + 1e-9)
        self.assertEqual(len(self.notes), 1)
        self.assertIn("COVERED CALL: selling 1 VOO", result)

    def test_two_contracts_need_200_shares(self):
        for shares, qty in ((99, 0), (100, 1), (199, 1), (200, 2)):
            _, orders = self.run_calls(FakeIB().setup(shares))
            self.assertEqual(sum(o.totalQuantity for _, o in orders), qty, shares)

    def test_never_twice_on_the_same_shares(self):
        for state in ({"short": [(call(), 1)]}, {"trades": [order(call(), "SELL")]},
                      {"trades": [order(stock(), "SELL", 50, kind="MKT")]}):
            _, orders = self.run_calls(FakeIB().setup(113, **state))
            self.assertEqual(orders, [], state)
            self.assertEqual(self.notes, [])

    def test_no_quote_or_a_wide_one_sells_nothing(self):
        for bid, ask in ((math.nan, math.nan), (-1, -1), (0, 2.0), (0.5, 3.0)):
            ib = FakeIB().setup()
            ib.reqTickers.side_effect = lambda *cs: [ticker(c, bid, ask) for c in cs]
            result, orders = self.run_calls(ib)
            self.assertEqual(orders, [])
            self.assertIn("not sold", result)

    def test_off_closed_or_sell_false(self):
        for kw in ({"cfg": {**CFG, "covered_calls": {}}}, {"is_open": False}, {"sell": False}):
            self.assertEqual(self.run_calls(FakeIB().setup(), **kw)[1], [])

    def test_rejection_is_reported(self):
        self.assertIn("options permission", self.run_calls(FakeIB().setup(), status="Inactive")[0])

    def test_uncovered_calls_raise_a_warning(self):
        self.assertIn("no limit", self.run_calls(FakeIB().setup(50, short=[(call(), 1)]))[0])


class ExpiryDay(Base):
    day = date(2027, 2, 5)

    def test_bought_back_near_or_above_the_strike(self):
        for strike in (670.0, 685.0):
            ib = FakeIB().setup(short=[(call(strike), 1)])
            ib.reqTickers.side_effect = lambda *cs: [ticker(c, 9.9, 10.14) for c in cs]
            _, orders = self.run_calls(ib, self.day)
            (contract, o), = orders  # and no new call while this one is open
            self.assertEqual((o.action, o.totalQuantity, o.lmtPrice, contract.strike), ("BUY", 1, 10.2, strike))

    def test_left_alone_when_far_below_or_not_expiring(self):
        self.assertEqual(self.run_calls(FakeIB().setup(short=[(call(715.0), 1)]), self.day)[1], [])
        self.assertEqual(self.run_calls(FakeIB().setup(short=[(call(670.0), 1)]), TODAY)[1], [])

    def test_not_ordered_twice_and_needs_cash(self):
        open_order = [order(call(670.0), "BUY")]
        self.assertEqual(self.run_calls(FakeIB().setup(short=[(call(670.0), 1)], trades=open_order), self.day)[1], [])
        result, orders = self.run_calls(FakeIB().setup(short=[(call(670.0), 1)]), self.day, cash=10.0)
        self.assertEqual(orders, [])
        self.assertIn("not enough US dollars", result)


class SharesBehindCalls(unittest.TestCase):
    def with_core(self, fn, ib, cash):
        client = MagicMock()
        client.get_account_value.return_value = EQUITY
        with patch.object(allocator, "_client", return_value=client), \
                patch.object(allocator.broker, "trading_session", return_value=contextlib.nullcontext(ib)), \
                patch.object(allocator, "REBALANCE_FILE", Path(tempfile.mkdtemp()) / "r.json"), \
                patch.object(allocator, "is_market_open", return_value=True), \
                patch.object(usd_cash, "usd_balance", return_value=cash), \
                patch.object(allocator, "_market", return_value="Filled") as market:
            try:
                fn()
            except usd_cash.InsufficientUSD:
                pass
        return [c.args[1:] for c in market.call_args_list]

    def test_option_is_not_mistaken_for_shares(self):
        ib = FakeIB().setup(113, short=[(call(), 1)])
        self.assertEqual(allocator._held(ib, "VOO"), (113, SPOT))
        self.assertEqual(self.with_core(lambda: allocator.rebalance_core(CFG), ib, 90_000.0), [])  # on target

    def test_paying_for_a_trade_keeps_them(self):
        def pay():
            allocator.raise_cash(ib, CFG, 13_500)  # 20 shares: the 40% floor alone would allow 22
        ib = FakeIB().setup(113)
        self.assertEqual(self.with_core(pay, ib, 0.0)[0][1], "SELL")
        for state in ({"short": [(call(), 1)]}, {"trades": [order(call(), "SELL")]}):
            ib = FakeIB().setup(113, **state)
            self.assertEqual(self.with_core(pay, ib, 0.0), [])

    def test_rebalance_keeps_them(self):
        ib = FakeIB().setup(150, short=[(call(), 1)])
        self.assertEqual(self.with_core(lambda: allocator.rebalance_core(CFG), ib, 0.0), [("VOO", "SELL", 36)])
        ib = FakeIB().setup(150, short=[(call(), 1), (call(720.0), 0)], trades=[])
        ib.positions.return_value[0].position = -2  # nothing free
        self.assertEqual(self.with_core(lambda: allocator.rebalance_core(CFG), ib, 0.0), [])

    def test_option_orders_in_cash_checks(self):
        trades = [order(call(), "BUY", 1, 2.0), order(call(), "SELL", 1, kind="MKT")]
        self.assertEqual(usd_cash.open_buys_usd(trades, lambda s: 0), 200.0)
        self.assertEqual(usd_cash.pending_sells(trades, "VOO"), 0)


class Reports(unittest.TestCase):
    def test_audit_accepts_the_bots_calls_only(self):
        audit = lambda c, cfg: order_audit.unexpected_orders(cfg, [order(c, "SELL")], {}, set())
        self.assertEqual(audit(call(), CFG), [])
        self.assertEqual(len(audit(call(sym="CSCO"), CFG)), 1)
        self.assertEqual(len(audit(call(), {**CFG, "covered_calls": {}})), 1)

    def test_snapshot_and_texts(self):
        self.assertEqual(op.label(call()), "VOO 05Feb27 715C")
        ib = MagicMock()
        ib.usd_per_base.return_value = 1.0
        ib.get_account_value.return_value = EQUITY
        ib.get_daily_pnl.return_value = 0.0
        ib.ib.portfolio.return_value = [NS(contract=NS(**vars(call()), currency="USD"), position=-1, averageCost=200.0,
                                           marketPrice=1.0, marketValue=-100.0, unrealizedPNL=100.0)]
        ib.ib.reqAllOpenOrders.return_value = []
        with patch.object(reports, "_client", return_value=ib):
            snap = reports.snapshot(CFG)
        text = reports.positions_text(snap)
        self.assertIn("VOO 05Feb27 715C: -1 @ 2.00, now 1.00 (+50.0%", text)
        self.assertNotIn("WARNING", text)
        p, = stats._account_section(snap, CFG)["positions"]
        self.assertEqual((p["role"], p["no_stop"], p["change_pct"]), ("option", False, 50.0))


if __name__ == "__main__":
    unittest.main()
