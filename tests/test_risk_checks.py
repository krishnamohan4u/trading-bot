import unittest

import numpy as np
import pandas as pd

from app import option_checks as oc, risk_checks as rc
from app.notifications import format_proposal_message
from app.proposals_runner import account_checks
from app.stats import edge_lines

IDX = pd.bdate_range("2026-01-01", periods=200)


def series(seed, base=None, noise=0.01):
    rng = np.random.default_rng(seed)
    r = rng.normal(0, noise, len(IDX)) if base is None else base + rng.normal(0, noise, len(IDX))
    return pd.Series(100 * np.cumprod(1 + r), index=IDX), r


SPY, SPY_R = series(1)
TWIN, _ = series(2, base=1.5 * SPY_R, noise=0.002)   # moves with SPY, beta about 1.5
LONER, _ = series(3)                                 # independent

CFG = {"risk": {"risk_per_trade_pct": 1.0}, "risk_checks": {"max_correlated_risk_pct": 3.0}}


class Correlation(unittest.TestCase):
    def test_correlation_and_beta(self):
        self.assertGreater(rc.correlation(TWIN, SPY), 0.9)
        self.assertLess(abs(rc.correlation(LONER, SPY)), 0.3)
        self.assertAlmostEqual(rc.beta(TWIN, SPY), 1.5, delta=0.1)

    def test_too_little_history_is_none(self):
        self.assertIsNone(rc.correlation(SPY.tail(10), TWIN.tail(10)))

    def test_group_and_size_cap(self):
        held = [{"symbol": "AAA", "closes": TWIN, "risk_usd": 1000.0},
                {"symbol": "BBB", "closes": LONER, "risk_usd": 1000.0}]
        group = rc.correlated_group(SPY, held, 0.7, 63)
        self.assertEqual([g["symbol"] for g in group], ["AAA"])
        # 3% of 100k = 3000; AAA uses 1000; room 2000 at 5/share = 400 shares
        self.assertEqual(rc.size_within_group_cap(1000, 5.0, group, 100_000, 3.0), 400)
        self.assertEqual(rc.size_within_group_cap(100, 5.0, group, 100_000, 3.0), 100)
        self.assertEqual(rc.size_within_group_cap(100, 5.0, group, 100_000, 1.0), 0)
        self.assertEqual(rc.size_within_group_cap(1000, 5.0, group, 100_000, 0), 1000)  # off


class Stress(unittest.TestCase):
    def test_whole_account_loss(self):
        out = rc.stress_test([{"value": 50_000, "beta": 1.0}, {"value": 10_000, "beta": 2.0},
                              {"value": 5_000, "beta": None}], 100_000, [5, 10])
        self.assertEqual(out[0]["loss_usd"], 2500 + 1000 + 250)
        self.assertEqual(out[1]["loss_pct"], 7.5)

    def test_loss_capped_at_value_and_block(self):
        out = rc.stress_test([{"value": 1000, "beta": 20.0}], 10_000, [10])
        self.assertEqual(out[0]["loss_usd"], 1000)
        self.assertIn("lose 10.0%", rc.stress_blocks(out, 5.0))
        self.assertIsNone(rc.stress_blocks(out, 0))


class Holdings(unittest.TestCase):
    def test_risk_from_stop_default_and_core(self):
        reg = {"proposals": {"a": {"symbol": "MSFT", "execution_status": "PAPER_ORDER_FILLED",
                                   "stop_price": 90.0, "current_stop_price": 95.0}}}
        items = [{"symbol": "MSFT", "qty": 10, "price": 100.0},
                 {"symbol": "UNH", "qty": 10, "price": 300.0},
                 {"symbol": "VOO", "qty": 10, "price": 600.0}]
        h = {x["symbol"]: x for x in rc.holdings_with_risk(items, reg, {"VOO"}, 100_000, 1.0)}
        self.assertEqual(h["MSFT"]["risk_usd"], 50.0)          # 10 x (100 - 95)
        self.assertEqual(h["UNH"]["risk_usd"], 1000.0)         # 1% of equity
        self.assertEqual((h["VOO"]["role"], h["VOO"]["risk_usd"]), ("core", 0.0))


class Expectancy(unittest.TestCase):
    def test_page_five_math(self):
        e = rc.expectancy([250, 250, -100, -100, -100])
        self.assertEqual(e["win_rate_pct"], 40.0)
        self.assertEqual(e["expectancy"], 40.0)                # 0.4 x 250 - 0.6 x 100
        self.assertAlmostEqual(e["needed_win_rate_pct"], 28.6, places=1)
        self.assertIsNone(rc.expectancy([])["expectancy"])
        self.assertIn("too few", " ".join(edge_lines(e)))


class AccountChecks(unittest.TestCase):
    def proposal(self, size=1000):
        return {"symbol": "NEW", "side": "BUY", "entry_price": 100.0, "stop_price": 95.0,
                "size": size, "risk_usd": size * 5.0, "risk_pct": size * 5.0 / 1000, "rationale": "x"}

    def test_cut_to_fit_group_and_card_shows_it(self):
        holdings = [{"symbol": "AAA", "role": "trade", "closes": TWIN, "risk_usd": 1000.0,
                     "value": 20_000, "beta": 1.5},
                    {"symbol": "VOO", "role": "core", "closes": SPY, "risk_usd": 0.0,
                     "value": 50_000, "beta": 1.0}]
        p = self.proposal()
        self.assertIsNone(account_checks(p, SPY, SPY, holdings, 100_000, CFG))
        self.assertEqual(p["size"], 400)
        self.assertEqual(p["correlated_risk_pct"], 3.0)
        self.assertEqual([g["symbol"] for g in p["correlated_with"]], ["AAA"])  # core not counted
        text = format_proposal_message(p)
        self.assertIn("Moves with: AAA", text)
        self.assertIn("SPY -10%", text)

    def test_blocked_when_group_is_full(self):
        holdings = [{"symbol": "AAA", "role": "trade", "closes": TWIN, "risk_usd": 3000.0,
                     "value": 20_000, "beta": 1.5}]
        self.assertIn("moves with AAA", account_checks(self.proposal(), SPY, SPY, holdings, 100_000, CFG))

    def test_no_history_still_stress_tested(self):
        p = self.proposal(10)
        self.assertIsNone(account_checks(p, None, None, [], 100_000, CFG))
        self.assertEqual(p["stress"][1]["loss_usd"], 100.0)    # 1000 USD x beta 1 x 10%


def leg(kind, strike, qty, price):
    return {"kind": kind, "strike": strike, "qty": qty, "price": price}


Q = {"bid": 1.00, "ask": 1.02, "open_interest": 5000}


class Options(unittest.TestCase):
    # Guide page 15, SPY January 29 trades.
    def test_bought_call(self):
        legs = [leg("C", 700, 1, 16.33)]
        self.assertEqual(oc.max_loss(legs), 1633.0)
        self.assertIsNone(oc.max_profit(legs))

    def test_call_spread(self):
        legs = [leg("C", 700, 1, 16.33), leg("C", 730, -1, 4.55)]
        self.assertEqual(oc.max_loss(legs), 1178.0)
        self.assertEqual(oc.max_profit(legs), 1822.0)
        self.assertTrue(oc.is_defined_risk(legs))

    def test_put_credit_spread(self):
        legs = [leg("P", 660, -1, 9.10), leg("P", 640, 1, 5.96)]
        self.assertEqual(oc.max_loss(legs), 1686.0)
        self.assertEqual(oc.max_profit(legs), 314.0)

    def test_undefined_risk_refused(self):
        strangle = [leg("P", 640, -1, 5.0), leg("C", 740, -1, 3.49)]
        self.assertIsNone(oc.max_loss(strangle))
        self.assertFalse(oc.is_defined_risk([leg("P", 660, -1, 9.10)]))
        r = oc.check_option_trade(strangle, [Q, Q], 250_000, 44, {})
        self.assertFalse(r["ok"])
        self.assertIn("undefined risk", " ".join(r["reasons"]))

    def test_sizing_never_rounds_up(self):
        legs = [leg("C", 700, 1, 16.33), leg("C", 730, -1, 4.55)]
        ok = oc.check_option_trade(legs, [Q, Q], 250_000, 44, {})
        self.assertTrue(ok["ok"], ok["reasons"])
        self.assertEqual(ok["contracts"], 2)                   # 2500 // 1178
        small = oc.check_option_trade(legs, [Q, Q], 100_000, 44, {})
        self.assertEqual(small["contracts"], 0)
        self.assertIn("smaller version", " ".join(small["reasons"]))

    def test_wide_spread_and_short_expiry(self):
        legs = [leg("P", 735, 1, 46.70)]
        r = oc.check_option_trade(legs, [{"bid": 43.87, "ask": 46.70, "open_interest": 500}],
                                  1_000_000, 10, {})
        text = " ".join(r["reasons"])
        self.assertIn("bid-ask gap", text)
        self.assertIn("days to expiry", text)


if __name__ == "__main__":
    unittest.main()
