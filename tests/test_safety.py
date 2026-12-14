import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app import paper_executor, paper_preflight, proposal_store as store, safety

LIMITS = {"max_approved_proposals": 5, "max_total_approved_risk_pct": 10,
          "block_duplicate_symbols": True}


def config(**over):
    cfg = {
        "execution_mode": "PAPER_APPROVAL_REQUIRED",
        "kill_switch": False,
        "broker": {"host": "x", "port": 1, "client_id": 1},
        "risk": {"max_open_positions": 2, "max_new_trades_per_day": 1,
                 "daily_loss_breaker_pct": 4.0, "max_position_value_pct": 10.0,
                 "max_total_exposure_pct": 30.0},
        "approval_limits": LIMITS,
    }
    cfg.update(over)
    return cfg


class FakeIB:
    daily_pnl = 0.0
    held = set()
    gross = 0.0

    def __init__(self, **_): pass
    def connect(self): pass
    def disconnect(self): pass
    def get_account_value(self, key):
        return self.gross if key == "GrossPositionValue" else 250000.0
    def get_daily_pnl(self): return self.daily_pnl
    def occupied_symbols(self, exclude=frozenset()): return self.held - set(exclude)
    def holdings_value(self, symbols): return 0.0
    def has_open_position(self, s): return s in self.held
    def has_open_order(self, s): return False
    def get_stock_contract(self, s): return s
    def qualify_contract(self, c): return c
    def get_market_quote(self, c, **_): return {"price": 100.0, "source": "DELAYED"}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        FakeIB.daily_pnl, FakeIB.held, FakeIB.gross = 0.0, set(), 0.0
        for p in (patch.object(store, "PROPOSALS_FILE", tmp / "p.json"),
                  patch.object(safety, "STOP_FILE", tmp / "STOP"),
                  patch.object(paper_preflight, "IBClient", FakeIB)):
            p.start()
            self.addCleanup(p.stop)

    def ready(self, pid="a", symbol="AAPL", size=100):
        store.save_proposal({"id": pid, "symbol": symbol, "entry_price": 100.0,
                             "stop_price": 97.5, "size": size,
                             "risk_usd": size * 2.5}, 30)
        store.decide_proposal(pid, "APPROVED", 1, "u", LIMITS, 250000)
        store.confirm_paper_order(pid, 1, "u")

    def failed(self, cfg=None, pid="a"):
        result = paper_preflight.run_paper_preflight(pid, cfg or config())
        return [c["name"] for c in result["checks"] if not c["passed"]]


class PreflightTests(Base):
    def test_clean_proposal_passes(self):
        self.ready()
        self.assertEqual(self.failed(), [])

    def test_stop_file(self):
        self.ready()
        safety.STOP_FILE.touch()
        self.assertEqual(self.failed(), ["stop_file"])

    def test_daily_loss_breaker(self):
        self.ready()
        FakeIB.daily_pnl = -11000.0
        self.assertEqual(self.failed(), ["daily_loss"])

    def test_missing_pnl_blocks(self):
        self.ready()
        FakeIB.daily_pnl = None
        self.assertEqual(self.failed(), ["daily_loss"])

    def test_daily_trade_limit(self):
        self.ready("a")
        store.mark_proposal_as_staged("a", 1, 2)
        self.ready("b", "MSFT")
        self.assertEqual(self.failed(pid="b"), ["daily_trade_count"])

    def test_yesterday_does_not_count(self):
        old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        registry = {"proposals": {"a": {"staged_at_utc": old}}}
        self.assertEqual(safety.staged_today(registry, datetime.now(timezone.utc)), 0)

    def test_max_positions(self):
        self.ready()
        FakeIB.held = {"X", "Y"}
        self.assertEqual(self.failed(), ["open_positions"])

    def test_position_value(self):
        self.ready(size=600)
        self.assertEqual(self.failed(), ["position_value"])

    def test_total_exposure(self):
        self.ready()
        FakeIB.gross = 70000.0
        self.assertEqual(self.failed(), ["total_exposure"])

    def test_size_cap(self):
        self.assertEqual(safety.cap_size(1500, 250000, 100.0, 10.0), 250)


class StateTests(Base):
    def test_staged_still_blocks_duplicates(self):
        self.ready("a")
        store.mark_proposal_as_staged("a", 1, 2)
        store.save_proposal({"id": "b", "symbol": "AAPL", "risk_usd": 1}, 30)
        result = store.decide_proposal("b", "APPROVED", 1, "u", LIMITS, 250000)[0]
        self.assertEqual(result, "BLOCKED_BY_RISK_GATE")

    def test_staged_cannot_be_canceled_or_reconfirmed(self):
        self.ready()
        store.mark_proposal_as_staged("a", 1, 2)
        self.assertEqual(store.cancel_approved_proposal("a", 1, "u")[0], "HAS_BROKER_ORDER")
        self.assertEqual(store.confirm_paper_order("a", 1, "u")[0], "NOT_APPROVED")


class StagingTests(Base):
    def test_failed_preflight_never_reaches_broker(self):
        self.ready()
        with patch.object(paper_executor, "verify_paper_account") as broker:
            result = paper_executor.submit_staged_order("a", config(kill_switch=True))
        self.assertEqual(result.status, "BLOCKED")
        broker.assert_not_called()

    def test_missing_dollars_never_reach_broker(self):
        self.ready()
        with patch("app.allocator.purchase_block_reason", return_value="Not enough US dollars"), \
             patch.object(paper_executor, "verify_paper_account") as broker:
            result = paper_executor.submit_staged_order("a", config())
        self.assertEqual((result.status, result.detail), ("BLOCKED", "Not enough US dollars"))
        broker.assert_not_called()

    def test_stages_untransmitted_bracket(self):
        self.ready()
        sent = []

        def connect(app, *_):
            app.nextValidId(10)

        def place(app, order_id, contract, order):
            sent.append((order_id, order))
            app.order_status = {"status": "PreSubmitted"}

        client = paper_executor.EClient
        with patch.object(paper_executor, "verify_paper_account",
                          return_value=(True, "DU1", ["DU1"])), \
             patch("app.allocator.purchase_block_reason", return_value=None) as cash, \
             patch.object(client, "connect", connect), \
             patch.object(client, "run", lambda app: None), \
             patch.object(client, "disconnect", lambda app: None), \
             patch.object(client, "placeOrder", place):
            result = paper_executor.submit_staged_order("a", config())

        self.assertEqual(result.status, "STAGED")
        self.assertEqual(cash.call_args.args[1], 10000.0)  # 100 shares at 100
        (buy_id, buy), (_, stop) = sent
        self.assertEqual((buy.action, stop.action, stop.orderType), ("BUY", "SELL", "STP"))
        self.assertEqual((stop.parentId, stop.auxPrice, stop.totalQuantity), (buy_id, 97.5, 100))
        self.assertFalse(buy.transmit or stop.transmit)


if __name__ == "__main__":
    unittest.main()
