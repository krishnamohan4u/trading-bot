import contextlib
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

from app import allocator, covered_calls as cc, option_trades as ot, order_audit, safety, telegram_listener as tl
from app import usd_cash
from app.market_hours import NY

NOW = datetime(2026, 12, 28, 15, 46, tzinfo=NY)
EXPIRY, EQUITY, SPOT, VOL = "20270319", 154_000.0, 100.0, 0.30
CFG = {"options": {"enabled": True}, "risk": {"daily_loss_breaker_pct": 4.0, "max_position_value_pct": 12.0},
       "broker": {"host": "x", "port": 4002, "client_id": 1}, "strategy": {"name": "turtle_v1", "params": {}},
       "portfolio": {"core_spy_pct": 0}, "automation": {"auto_execute": True}, "proposal_expiry_minutes": 30}


def with_options(**kw):
    return {**CFG, "options": {**CFG["options"], **kw}}


def call(strike=98.0, con_id=9, sym="ABC", expiry=EXPIRY):
    return NS(secType="OPT", symbol=sym, conId=con_id, strike=strike, right="C", multiplier="100", exchange="",
              lastTradeDateOrContractMonth=expiry)


def ticker(contract, bid, ask):
    return NS(contract=contract, bid=bid, ask=ask)


def order(contract, action, qty=1, price=7.0, status="Submitted", ref=""):
    return NS(contract=contract, order=NS(action=action, totalQuantity=qty, lmtPrice=price, auxPrice=0, tif="DAY",
                                          orderType="LMT", orderRef=ref, orderId=5),
              orderStatus=NS(status=status, filled=0, remaining=qty))


class Base(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.ib, self.client, self.notes = MagicMock(), MagicMock(), []
        self.ib.positions.return_value, self.ib.openTrades.return_value, self.ib.fills.return_value = [], [], []
        self.ib.qualifyContracts.return_value = [call()]
        self.quote(6.90, 7.00)
        self.status = "Submitted"
        self.ib.placeOrder.side_effect = lambda c, o: NS(contract=c, order=o, orderStatus=NS(status=self.status))
        self.client.get_account_value.return_value, self.client.get_daily_pnl.return_value = EQUITY, 0.0
        self.open, self.signal = MagicMock(return_value=True), MagicMock(return_value=None)
        self.cash = 50_000.0
        self.session = MagicMock(side_effect=lambda *a, **k: contextlib.nullcontext(self.ib))
        for p in (patch.object(ot, "FILE", tmp / "options.json"), patch.object(safety, "STOP_FILE", tmp / "STOP"),
                  patch.object(ot.broker, "trading_session", self.session),
                  patch.object(ot, "_client", return_value=self.client),
                  patch.object(allocator, "_client", return_value=self.client),
                  patch.object(usd_cash, "usd_balance", side_effect=lambda ib: self.cash),
                  patch.object(ot, "is_market_open", self.open), patch.object(ot, "now_ny", return_value=NOW)):
            p.start()
            self.addCleanup(p.stop)

    def quote(self, bid, ask):
        self.ib.reqTickers.side_effect = lambda *cs: [ticker(c, bid, ask) for c in cs]

    def offer(self, trade_id="t", status="PENDING", minutes=30, **kw):
        now = datetime.now(timezone.utc)
        return ot._update(trade_id, **{
            "id": trade_id, "symbol": "ABC", "label": "ABC 19Mar27 98C", "con_id": 9, "strike": 98.0, "expiry": EXPIRY,
            "qty": 2, "ask": 7.0, "delta": 0.6, "spot": SPOT, "equity": EQUITY, "status": status,
            "created_at": now.isoformat(), "expires_at": (now + timedelta(minutes=minutes)).isoformat(), **kw})

    def state(self, trade_id="t"):
        return ot.load()[trade_id]["status"]

    def placed(self):
        return [(c.args[1].action, c.args[1].totalQuantity, c.args[1].lmtPrice)
                for c in self.ib.placeOrder.call_args_list]

    def hold(self, qty=2, avg=7.0):
        self.ib.positions.return_value = [NS(contract=call(), position=qty, avgCost=avg * 100)] if qty else []


class Approve(Base):
    def test_buys_at_the_offered_price(self):
        self.offer()
        self.assertIn("PLACED: buy 2", ot.approve("t", CFG))
        self.assertEqual(self.placed(), [("BUY", 2, 7.0)])
        sent = self.ib.placeOrder.call_args.args[1]
        self.assertEqual((sent.tif, sent.orderRef), ("DAY", "optcall:t"))
        self.assertEqual(self.state(), "ORDERED")

    def test_second_tap_buys_nothing(self):
        self.offer()
        ot.approve("t", CFG)
        self.assertIn("Already", ot.approve("t", CFG))
        self.assertEqual(len(self.placed()), 1)

    def refused(self, text, cfg=CFG):
        self.assertIn(text, ot.approve("t", cfg))
        self.assertEqual(self.placed(), [])

    def test_expired_offer(self):
        self.offer(minutes=-1)
        self.refused("expired")

    def test_switched_off_stopped_or_closed(self):
        self.offer()
        self.refused("switched off", with_options(enabled=False))
        self.open.return_value = False
        self.refused("market is closed")
        self.open.return_value = True
        safety.STOP_FILE.touch()
        self.refused("stopped")
        self.assertEqual(self.state(), "PENDING")  # can still be approved after /resume

    def test_never_with_shares_or_an_order_in_the_same_stock(self):
        self.offer()
        self.ib.positions.return_value = [NS(contract=NS(secType="STK", symbol="ABC", conId=1), position=10, avgCost=1)]
        self.refused("already a position")
        self.offer("u")
        self.ib.positions.return_value = []
        self.ib.openTrades.return_value = [order(NS(secType="STK", symbol="ABC", conId=1), "BUY")]
        self.assertIn("already a position or order", ot.approve("u", CFG))
        self.assertEqual(self.placed(), [])

    def test_limits(self):
        for i in range(5):
            self.offer(f"open{i}", status="OPEN", con_id=100 + i, symbol=f"S{i}")
        self.offer()
        self.refused("limit 5")

    def test_two_per_day(self):
        today = NOW.astimezone(timezone.utc).isoformat()
        for i in range(2):
            self.offer(f"d{i}", status="CLOSED", ordered_at=today)
        self.offer()
        self.refused("limit 2")

    def test_daily_loss_and_missing_account_data(self):
        for pnl, text in ((-7_000.0, "loss limit"), (None, "unavailable")):
            self.client.get_daily_pnl.return_value = pnl
            self.offer()
            self.refused(text)

    def test_cost_over_the_budget(self):
        self.offer(qty=3)  # 2,100 USD; 1% of the account is 1,540
        self.refused("over 1.0%")

    def test_price_ran_away_or_is_missing(self):
        self.offer()
        self.quote(7.9, 8.0)
        self.refused("price rose")
        self.offer()
        self.quote(float("nan"), -1)
        self.refused("no usable price")

    def test_not_enough_dollars(self):
        self.cash = 1_000.0
        self.offer()
        self.refused("Not enough US dollars")
        self.assertEqual(self.state(), "BLOCKED")

    def test_rejected_by_ibkr(self):
        self.status = "Inactive"
        self.offer()
        self.assertIn("did not accept", ot.approve("t", CFG))
        self.assertEqual(self.state(), "REJECTED")

    def test_error_after_sending_stays_tracked(self):
        self.ib.placeOrder.side_effect = ConnectionError("lost")
        self.offer()
        with self.assertLogs("app.option_trades", "ERROR"):
            self.assertIn("UNCLEAR", ot.approve("t", CFG))
        self.assertEqual(self.state(), "ORDERED")

    def test_error_before_sending(self):
        self.session.side_effect = ConnectionError("down")
        self.offer()
        with self.assertLogs("app.option_trades", "ERROR"):
            self.assertIn("NOT PLACED", ot.approve("t", CFG))
        self.assertEqual(self.state(), "BLOCKED")

    def test_skip(self):
        self.offer()
        self.assertIn("Skipped", ot.reject("t"))
        self.refused("Already SKIPPED")


class Monitor(Base):
    def setUp(self):
        super().setUp()
        for p in (patch("app.exit_monitor._daily", return_value=NS(empty=False)),
                  patch("app.data.indicator_frame", return_value=MagicMock()),
                  patch("app.strategies.get_strategy", return_value=NS(exit_signal=self.signal)),
                  patch.object(ot.broker, "stock", return_value=NS())):
            p.start()
            self.addCleanup(p.stop)

    def run_monitor(self, cfg=CFG):
        return ot.monitor_options(cfg, self.notes.append)

    def test_nothing_to_watch_does_not_connect(self):
        self.offer()
        self.assertEqual(self.run_monitor(), [])
        self.session.assert_not_called()

    def test_order_working_then_filled(self):
        self.offer(status="ORDERED")
        self.ib.openTrades.return_value = [order(call(), "BUY")]
        self.assertEqual(self.run_monitor(), [])
        self.ib.openTrades.return_value = []
        self.hold(2, 6.95)
        self.assertIn("OPTION BOUGHT: 2", self.run_monitor()[0])
        self.assertEqual((self.state(), ot.load()["t"]["cost"]), ("OPEN", 6.95))

    def test_order_not_filled(self):
        self.offer(status="ORDERED")
        self.assertIn("NOT FILLED", self.run_monitor()[0])
        self.assertEqual(self.state(), "NOT_FILLED")

    def test_holds_while_no_rule_is_met(self):
        self.offer(status="OPEN", cost=7.0)
        self.hold()
        self.assertEqual((self.run_monitor(), self.placed()), ([], []))

    def test_sells_at_half_the_cost_even_when_stopped_or_off(self):
        safety.STOP_FILE.touch()
        self.offer(status="OPEN", cost=7.0)
        self.hold()
        self.quote(3.52, 3.70)
        self.assertEqual(self.run_monitor(with_options(enabled=False)), [])
        self.quote(3.45, 3.60)
        self.assertIn("SELLING", self.run_monitor(with_options(enabled=False))[0])
        self.assertEqual(self.placed(), [("SELL", 2, 3.4)])

    def test_sells_on_the_stock_signal(self):
        self.offer(status="OPEN", cost=7.0)
        self.hold()
        self.signal.return_value = "turtle exit: below the 20-day low"
        self.assertIn("20-day low", self.run_monitor()[0])

    def test_sells_three_weeks_before_expiry(self):
        for expiry, sells in (("20270119", 0), ("20270118", 1)):
            self.ib.placeOrder.reset_mock()
            self.offer(status="OPEN", cost=7.0, expiry=expiry)
            self.hold()
            self.run_monitor()
            self.assertEqual(len(self.placed()), sells)

    def test_unfilled_sale_follows_the_price_without_a_second_order(self):
        self.offer(status="CLOSING", cost=7.0, exit_reason="x")
        self.hold()
        working = order(call(), "SELL", 2, 3.4)
        self.ib.openTrades.return_value = [working]
        self.quote(3.1, 3.3)
        self.run_monitor()
        self.assertEqual(self.placed(), [("SELL", 2, 3.1)])
        self.assertIs(self.ib.placeOrder.call_args.args[1], working.order)  # changed, not added
        self.run_monitor()
        self.assertEqual(len(self.placed()), 1)

    def test_partly_sold_sells_only_the_rest(self):
        self.offer(status="CLOSING", cost=7.0, exit_reason="x")
        self.hold(1)
        self.run_monitor()
        self.assertEqual(self.placed(), [("SELL", 1, 6.9)])

    def test_closed_with_profit(self):
        self.offer(status="CLOSING", cost=7.0)
        self.ib.fills.return_value = [NS(contract=call(), execution=NS(side="SLD", shares=2, price=9.0))]
        self.assertIn("+400 USD", self.run_monitor()[0])
        self.assertEqual(self.state(), "CLOSED")
        self.assertIn("+400 USD in total", ot.options_text(CFG))

    def test_no_price_warns_once_and_keeps_trying(self):
        self.offer(status="OPEN", cost=7.0, expiry="20270104")
        self.hold()
        self.quote(float("nan"), float("nan"))
        self.run_monitor()
        self.run_monitor()
        self.assertEqual(len([n for n in self.notes if "WARNING" in n]), 1)
        self.quote(1.0, 1.1)
        self.run_monitor()
        self.assertEqual(self.placed(), [("SELL", 2, 1.0)])

    def test_one_failure_does_not_stop_the_others(self):
        self.offer("a", status="OPEN", cost=7.0, con_id=8)
        self.offer("b", status="ORDERED")
        with patch.object(ot, "_held", side_effect=[RuntimeError("x"), (0, 0.0)]), \
                self.assertLogs("app.option_trades", "ERROR"):
            self.run_monitor()
        self.assertEqual(self.state("b"), "NOT_FILLED")


class Scan(Base):
    def setUp(self):
        super().setUp()
        self.client.ib = self.ib
        self.client.occupied_symbols.return_value = {"HELD"}
        self.signals = [{"symbol": "ABC", "entry_price": SPOT}]
        self.scan = MagicMock(side_effect=lambda *a: (self.signals, ""))
        self.ib.reqSecDefOptParams.side_effect = lambda sym, *a: [
            NS(exchange="SMART", tradingClass=sym, multiplier="100", expirations=["20270115", EXPIRY, "20270618"],
               strikes=[float(k) for k in range(60, 140, 2)])]
        self.ib.qualifyContracts.side_effect = lambda *cs: [setattr(c, "conId", int(c.strike)) or c for c in cs]
        self.price_at(SPOT)
        for p in (patch("app.ib_client.IBClient", return_value=self.client), patch("app.proposals_runner.scan", self.scan),
                  patch.object(ot.broker, "stock", side_effect=lambda ib, s: NS(symbol=s, secType="STK", conId=1))):
            p.start()
            self.addCleanup(p.stop)

    def price_at(self, spot, gap=0.02):
        def quotes(*cs):
            mids = [cc._call(spot, c.strike, 81 / 365, VOL)[0] for c in cs]
            return [ticker(c, m * (1 - gap / 2), m * (1 + gap / 2)) for c, m in zip(cs, mids)]
        self.ib.reqTickers.side_effect = quotes

    def run_scan(self, cfg=CFG):
        return ot.scan_options(cfg, lambda text, markup=None: self.notes.append((text, markup)))

    def test_offers_a_call_near_the_wanted_delta_and_buys_nothing(self):
        self.assertIn("1 offered", self.run_scan())
        rec, = ot.load().values()
        self.assertEqual((rec["expiry"], rec["status"]), (EXPIRY, "PENDING"))
        self.assertAlmostEqual(rec["delta"], 0.60, delta=0.05)
        self.assertLessEqual(rec["qty"] * rec["ask"] * 100, EQUITY * 0.01)
        self.assertGreaterEqual(rec["qty"], 1)
        text, markup = self.notes[0]
        self.assertIn("Most you can lose", text)
        self.assertEqual(markup["inline_keyboard"][0][0]["callback_data"], f"OA:{rec['id']}")
        self.assertLessEqual(len(f"OA:{rec['id']}"), 64)  # Telegram's limit
        self.ib.placeOrder.assert_not_called()  # auto_execute is on in CFG

    def test_too_expensive_for_one_contract(self):
        self.price_at(SPOT)
        self.client.get_account_value.return_value = 20_000.0
        self.assertIn("one contract costs", self.run_scan())
        self.assertEqual(ot.load(), {})

    def test_wide_spread(self):
        self.price_at(SPOT, gap=0.30)
        self.assertIn("usable price", self.run_scan())

    def test_skips_held_and_already_offered(self):
        self.run_scan()
        self.run_scan()
        self.assertEqual(self.scan.call_args.args[3], {"HELD", "ABC"})

    def test_two_offers_at_most(self):
        self.signals = [{"symbol": s, "entry_price": SPOT} for s in ("A", "B", "C")]
        self.assertIn("2 offered", self.run_scan())

    def test_off_stopped_or_closed_does_nothing(self):
        self.run_scan(with_options(enabled=False))
        self.open.return_value = False
        self.run_scan()
        self.open.return_value = True
        safety.STOP_FILE.touch()
        self.run_scan()
        self.scan.assert_not_called()


class Wiring(Base):
    def test_off_unless_configured(self):
        self.assertFalse(ot.options_cfg({})["enabled"])

    def test_calls_do_not_use_up_stock_slots(self):
        self.offer(status="OPEN")
        self.offer("p", symbol="WAIT")
        self.assertEqual(ot.active_symbols(), {"ABC"})

    def test_audit_knows_the_bots_orders(self):
        check = lambda ref: order_audit.unexpected_orders({}, [order(call(), "BUY", ref=ref)], {}, set())
        self.assertEqual((check("optcall:t"), len(check(""))), ([], 1))

    def test_buttons_only_from_the_owner(self):
        for chat, calls in ((2, 0), (1, 1)):
            with patch.object(tl, "answer_callback_query"), patch.object(tl, "remove_buttons"), \
                    patch.object(tl, "run_in_thread") as run:
                tl.handle_callback("t", "1", {}, 0, CFG, {"id": "c", "data": "OA:abc", "from": {},
                                                          "message": {"chat": {"id": chat}, "message_id": 3}})
            self.assertEqual(run.call_count, calls)

    def test_schedule(self):
        from app import scheduler
        cfg = {**CFG, "automation": {"scan_time": "15:40", "scan_every_minutes": 0}}
        with patch.object(scheduler, "load_config", return_value=cfg):
            jobs = {j.id: j.trigger for j in scheduler.build_scheduler().get_jobs()}
        at = lambda k: f"{jobs[k].get_next_fire_time(None, NOW.replace(hour=0)):%H:%M}"
        self.assertEqual((at("options"), at("options_half_day")), ("15:46", "12:46"))


if __name__ == "__main__":
    unittest.main()
