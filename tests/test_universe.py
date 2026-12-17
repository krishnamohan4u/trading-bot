import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from app import universe
from app.backtest import select_universe


def bars(dollar_volume_by_day):
    idx = pd.bdate_range("2020-01-01", periods=len(dollar_volume_by_day))
    return pd.DataFrame({"close": 1.0, "volume": dollar_volume_by_day}, index=idx)


class SelectUniverseTests(unittest.TestCase):
    def test_ranks_by_past_dollar_volume_only(self):
        # B trades more before day 70 but A explodes from day 70 on: only the past counts.
        frames = {"A": bars([1] * 70 + [1000] * 30), "B": bars([10] * 100)}
        day = frames["A"].index[70]
        self.assertEqual(select_universe(frames, ["A", "B"], day, 1), ["B"])
        later = frames["A"].index[99]
        self.assertEqual(select_universe(frames, ["A", "B"], later, 1), ["A"])

    def test_needs_full_lookback(self):
        frames = {"A": bars([5] * 100), "NEW": bars([1] * 40 + [10**6] * 60).iloc[40:]}
        day = frames["A"].index[80]
        self.assertEqual(select_universe(frames, ["A", "NEW"], day, 2), ["A"])


class LiveWatchlistTests(unittest.TestCase):
    def setUp(self):
        p = patch.object(universe, "CACHE", Path(tempfile.mkdtemp()) / "u.json")
        p.start()
        self.addCleanup(p.stop)
        self.cfg = {"watchlist": ["X"], "universe": {"mode": "top_dollar_volume", "size": 2,
                                                     "pool": ["A", "B", "C"]}}

    def test_fixed_mode_uses_watchlist(self):
        self.assertEqual(universe.live_watchlist({"watchlist": ["X", "X", "Y"]}), ["X", "Y"])

    def test_cached_for_the_year(self):
        with patch.object(universe, "_rank", return_value=["A", "B"]) as rank:
            self.assertEqual(universe.live_watchlist(self.cfg, date(2026, 3, 1)), ["A", "B"])
            universe.live_watchlist(self.cfg, date(2026, 9, 1))
            self.assertEqual(rank.call_count, 1)
            universe.live_watchlist(self.cfg, date(2027, 1, 5))
            self.assertEqual(rank.call_count, 2)

    def test_refresh_failure_keeps_previous_list(self):
        with patch.object(universe, "_rank", return_value=["A", "B"]):
            universe.live_watchlist(self.cfg, date(2026, 3, 1))
        with patch.object(universe, "_rank", side_effect=OSError("offline")):
            self.assertEqual(universe.live_watchlist(self.cfg, date(2027, 1, 5)), ["A", "B"])

    def test_no_cache_and_failure_falls_back_to_watchlist(self):
        with patch.object(universe, "_rank", side_effect=OSError("offline")):
            self.assertEqual(universe.live_watchlist(self.cfg, date(2026, 3, 1)), ["X"])


if __name__ == "__main__":
    unittest.main()


class SP500Pool(unittest.TestCase):
    def test_sp500_keyword_reads_the_shipped_list(self):
        from app.universe import pool_symbols
        pool = pool_symbols({"pool": "sp500"})
        self.assertGreater(len(pool), 490)
        self.assertIn("BRK-B", pool)
        self.assertNotIn("", pool)
        self.assertEqual(pool_symbols({"pool": ["aapl", "AAPL", "msft"]}), ["AAPL", "MSFT"])
        with self.assertRaises(ValueError):
            pool_symbols({"pool": "nasdaq"})
