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
    def test_frame_matches_live_indicators_every_day(self):
        df = frame()
        full = indicator_frame(df)
        for end in (30, 120, 220, len(df)):
            live = compute_indicators(df.iloc[:end])
            row = full.iloc[end - 1]
            for key, value in live.items():
                if pd.isna(value):
                    self.assertTrue(pd.isna(row[key]), f"{key} at {end}")
                else:
                    self.assertAlmostEqual(float(row[key]), float(value), places=6, msg=f"{key} at {end}")

    def test_no_lookahead(self):
        df = frame()
        a = indicator_frame(df).iloc[199]
        changed = df.copy()
        changed.iloc[200:, :] *= 3
        b = indicator_frame(changed).iloc[199]
        pd.testing.assert_series_equal(a, b)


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
