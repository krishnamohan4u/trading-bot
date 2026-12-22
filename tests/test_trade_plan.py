import unittest
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from app.data import compute_indicators, indicator_frame
from app.proposal_store import active_approved_proposals
from app.trade_plan import (
    DEFAULT_EXITS,
    compute_stop,
    compute_target,
    market_regime_ok,
    position_size,
    trailing_stop,
)

EX = dict(DEFAULT_EXITS)


def frame(n=260, seed=1):
    rng = np.random.default_rng(seed)
    close = 100 * np.cumprod(1 + rng.normal(0.001, 0.015, n))
    idx = pd.bdate_range("2024-01-01", periods=n)
    return pd.DataFrame({
        "open": close * (1 + rng.normal(0, 0.003, n)),
        "high": close * 1.01,
        "low": close * 0.99,
        "close": close,
        "volume": rng.integers(500_000, 2_000_000, n).astype(float),
    }, index=idx)


class TradePlanTests(unittest.TestCase):
    def test_fixed_percent_target(self):
        self.assertEqual(compute_target(100.0, 96.0, {**EX, "take_profit_r": 0, "take_profit_pct": 5}), 105.0)
        self.assertIsNone(compute_target(100.0, 96.0, {**EX, "take_profit_r": 0, "take_profit_pct": 0}))

    def test_percent_target_wins_over_r(self):
        self.assertEqual(compute_target(100.0, 96.0, {**EX, "take_profit_r": 2, "take_profit_pct": 5}), 105.0)

    def test_stop_uses_atr(self):
        self.assertEqual(compute_stop(100.0, 2.0, EX), 96.0)

    def test_stop_never_wider_than_max_pct(self):
        self.assertEqual(compute_stop(100.0, 10.0, EX), 92.0)  # 2x10 ATR capped at 8%

    def test_stop_without_atr_uses_max_pct(self):
        self.assertEqual(compute_stop(100.0, None, EX), 92.0)
        self.assertEqual(compute_stop(100.0, float("nan"), EX), 92.0)

    def test_target_is_r_multiple(self):
        self.assertEqual(compute_target(100.0, 96.0, EX), 108.0)

    def test_size_limited_by_risk(self):
        # 1% of 100k = 1000 risk / 4 per share = 250 shares; value cap 10% = 100 shares
        self.assertEqual(position_size(100_000, 1.0, 100.0, 96.0, 50.0), 250)

    def test_size_limited_by_position_value(self):
        self.assertEqual(position_size(100_000, 1.0, 100.0, 96.0, 10.0), 100)

    def test_size_zero_for_bad_inputs(self):
        self.assertEqual(position_size(0, 1.0, 100.0, 96.0, 10.0), 0)
        self.assertEqual(position_size(100_000, 1.0, 100.0, 101.0, 10.0), 0)

    def test_market_filter(self):
        self.assertTrue(market_regime_ok({"current_price": 500, "sma_200": 480})[0])
        self.assertFalse(market_regime_ok({"current_price": 470, "sma_200": 480})[0])
        self.assertFalse(market_regime_ok({"current_price": 470, "sma_200": None})[0])

    def test_trailing_waits_for_one_r(self):
        self.assertEqual(trailing_stop(100, 96, 96, 103.9, 2.0, EX), 96)

    def test_trailing_moves_to_breakeven_then_trails(self):
        self.assertEqual(trailing_stop(100, 96, 96, 104, 2.0, EX), 100)       # 104-5 < entry -> breakeven
        self.assertEqual(trailing_stop(100, 96, 100, 110, 2.0, EX), 105)      # 110 - 2.5*2

    def test_trailing_never_lowers_stop(self):
        self.assertEqual(trailing_stop(100, 96, 106, 110, 2.0, EX), 106)


class IndicatorConsistencyTests(unittest.TestCase):
    def test_frame_matches_standalone_formulas_every_day(self):
        from app.data import compute_atr, compute_avg_volume, compute_return, compute_rsi, compute_sma

        df = frame()
        full = indicator_frame(df)
        for end in (30, 120, 220, len(df)):
            part = df.iloc[:end]
            close = part["close"]
            expected = {
                "sma_50": compute_sma(close, 50), "sma_200": compute_sma(close, 200),
                "return_1m_pct": compute_return(close, 21), "return_3m_pct": compute_return(close, 63),
                "avg_volume_30d": compute_avg_volume(part, 30), "rsi_14": compute_rsi(close, 14),
                "atr_14": compute_atr(part, 14),
            }
            row = full.iloc[end - 1]
            live = compute_indicators(part)
            for key, value in expected.items():
                if pd.isna(value):
                    self.assertTrue(pd.isna(row[key]) and pd.isna(live[key]), f"{key} at {end}")
                else:
                    self.assertAlmostEqual(float(row[key]), float(value), places=6, msg=f"{key} at {end}")
                    self.assertAlmostEqual(float(live[key]), float(value), places=6, msg=f"{key} at {end}")

    def test_no_lookahead(self):
        df = frame()
        a = indicator_frame(df).iloc[199]
        changed = df.copy()
        changed.iloc[200:, :] *= 3
        b = indicator_frame(changed).iloc[199]
        pd.testing.assert_series_equal(a, b)


class StrategyTests(unittest.TestCase):
    def setUp(self):
        from app.strategies import STRATEGIES

        self.s = STRATEGIES
        self.base = {"current_price": 110.0, "sma_50": 100.0, "sma_200": 90.0, "sma_100": 95.0,
                     "high_50_prev": 108.0, "low_10_prev": 104.0, "avg_volume_30d": 1e6,
                     "rsi_2": 5.0, "sma_5": 112.0, "return_12_1_pct": 30.0, "return_6m_pct": 15.0,
                     "volatility_60d_pct": 25.0}
        self.params = {"min_avg_volume_30d": 200_000}

    def test_breakout_entry(self):
        self.assertTrue(self.s["breakout_v1"].signal(self.base, self.params)[0])
        self.assertFalse(self.s["breakout_v1"].signal({**self.base, "high_50_prev": 111.0}, self.params)[0])
        self.assertFalse(self.s["breakout_v1"].signal({**self.base, "sma_50": 85.0}, self.params)[0])
        self.assertFalse(self.s["breakout_v1"].signal(self.base, self.params, "BLOCKED")[0])

    def test_breakout_exit_below_10_day_low(self):
        b = self.s["breakout_v1"]
        self.assertIsNone(b.exit_signal(self.base, None, self.params, EX))
        self.assertIsNotNone(b.exit_signal({**self.base, "current_price": 103.0}, None, self.params, EX))

    def test_missing_data_never_passes(self):
        for name, strat in self.s.items():
            self.assertFalse(strat.signal({**self.base, "sma_200": float("nan"),
                                           "return_1m_pct": None}, self.params)[0], name)

    def test_pullback_and_momentum(self):
        self.assertTrue(self.s["pullback_v1"].signal(self.base, self.params)[0])
        self.assertFalse(self.s["pullback_v1"].signal({**self.base, "rsi_2": 50.0}, self.params)[0])
        self.assertTrue(self.s["momentum_v1"].signal(self.base, self.params)[0])
        self.assertFalse(self.s["momentum_v1"].signal({**self.base, "return_12_1_pct": 5.0}, self.params)[0])

    def test_turtle(self):
        t = self.s["turtle_v1"]
        ind = {**self.base, "high_55_prev": 109.0, "low_20_prev": 100.0}
        self.assertTrue(t.signal(ind, self.params)[0])
        self.assertFalse(t.signal({**ind, "high_55_prev": 111.0}, self.params)[0])
        self.assertIsNone(t.exit_signal(ind, None, self.params, EX))
        self.assertIsNotNone(t.exit_signal({**ind, "current_price": 99.0}, None, self.params, EX))

    def test_minervini_template(self):
        m = self.s["minervini_v1"]
        ind = {**self.base, "sma_150": 95.0, "sma_200": 90.0, "sma_200_1m_ago": 88.0, "high_252": 115.0,
               "low_252": 70.0, "high_20_prev": 108.0, "return_6m_pct": 20.0, "return_12m_pct": 40.0,
               "spy_return_6m_pct": 5.0, "spy_return_12m_pct": 10.0}
        self.assertTrue(m.signal(ind, self.params)[0])
        self.assertFalse(m.signal({**ind, "sma_200_1m_ago": 91.0}, self.params)[0])   # 200-day falling
        self.assertFalse(m.signal({**ind, "spy_return_6m_pct": 25.0}, self.params)[0])  # lagging SPY
        self.assertFalse(m.signal({**ind, "high_252": 160.0}, self.params)[0])        # >25% below high

    def test_no_target_when_r_is_zero(self):
        self.assertIsNone(compute_target(100.0, 96.0, {**EX, "take_profit_r": 0}))


class PortfolioTests(unittest.TestCase):
    def test_allocator_symbols(self):
        from app.allocator_symbols import portfolio_symbols

        self.assertEqual(portfolio_symbols({}), set())
        cfg = {"portfolio": {"core_spy_pct": 30, "core_symbol": "VOO", "idle_cash": "tbills", "cash_symbol": "BIL"}}
        self.assertEqual(portfolio_symbols(cfg), {"VOO", "BIL"})
        self.assertEqual(portfolio_symbols({"portfolio": {"idle_cash": "tbills"}}), {"BIL"})

    def test_allocator_holdings_do_not_use_position_slots(self):
        from app.ib_client import IBClient

        class Pos:
            def __init__(self, s):
                self.contract = type("C", (), {"symbol": s})()
                self.position = 10

        c = IBClient("h", 1, 1)
        c.get_positions = lambda: [Pos("UNH"), Pos("VOO"), Pos("BIL")]
        c.get_open_trades = lambda: []
        self.assertEqual(c.occupied_symbols(exclude={"VOO", "BIL"}), {"UNH"})
        self.assertEqual(c.occupied_symbols(), {"UNH", "VOO", "BIL"})


class ActiveProposalTests(unittest.TestCase):
    def registry(self, **proposals):
        return {"proposals": {k: {"id": k, "status": "APPROVED", **v} for k, v in proposals.items()}}

    def test_expired_unsent_approval_is_not_active(self):
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        future = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        reg = self.registry(
            old={"execution_status": "PAPER_CONFIRMATION_RECORDED", "expires_at_utc": past},
            new={"execution_status": "PAPER_CONFIRMATION_RECORDED", "expires_at_utc": future},
        )
        self.assertEqual([p["id"] for p in active_approved_proposals(reg)], ["new"])

    def test_yesterdays_unfilled_entry_is_not_active(self):
        yesterday = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        now = datetime.now(timezone.utc).isoformat()
        reg = self.registry(
            old={"execution_status": "PAPER_ORDER_SUBMITTED", "transmitted_at_utc": yesterday},
            today={"execution_status": "PAPER_ORDER_SUBMITTED", "transmitted_at_utc": now},
            filled={"execution_status": "PAPER_ORDER_FILLED", "transmitted_at_utc": yesterday},
        )
        self.assertEqual(sorted(p["id"] for p in active_approved_proposals(reg)), ["filled", "today"])


if __name__ == "__main__":
    unittest.main()
