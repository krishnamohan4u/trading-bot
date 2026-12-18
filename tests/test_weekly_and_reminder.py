import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from app.weekly_report import build_report, outcome, week_days

MON = date(2026, 12, 14)


def prop(sym, day, **kw):
    return {"symbol": sym, "_day": day, **kw}


class WeeklyReport(unittest.TestCase):
    def test_week_is_monday_to_friday(self):
        self.assertEqual(week_days(date(2026, 12, 18)), (MON, date(2026, 12, 18)))

    def test_matched_missed_extra_and_held(self):
        signals = {(MON, "AAPL"), (MON, "CSCO"), (date(2026, 12, 15), "NVDA")}
        proposals = [prop("AAPL", MON, execution_status="PAPER_ORDER_FILLED"),
                     prop("TSLA", MON, status="EXPIRED")]
        text = build_report(signals, proposals, MON, date(2026, 12, 18), held={"CSCO"})
        self.assertIn("Bought as the backtest would: 1", text)
        self.assertIn("Missed (rules saw it, no proposal sent):\n- Tue 15 Dec NVDA", text)
        self.assertIn("Already held", text)
        self.assertIn("TSLA: no answer (expired)", text)

    def test_quiet_week(self):
        self.assertIn("agree", build_report(set(), [], MON, MON))

    def test_outcomes(self):
        self.assertEqual(outcome({"execution_status": "POSITION_CLOSED"}), "bought")
        self.assertEqual(outcome({"status": "REJECTED"}), "rejected")
        self.assertEqual(outcome({"status": "APPROVED", "execution_status": "PAPER_ORDER_EXPIRED"}),
                         "approved, order expired unfilled")


class Reminder(unittest.TestCase):
    def test_only_live_pending_proposals_are_reminded(self):
        import app.scheduler as sch
        now = datetime(2026, 12, 18, 20, 55, tzinfo=timezone.utc)
        later, earlier = (now + timedelta(minutes=15)).isoformat(), (now - timedelta(minutes=1)).isoformat()
        reg = {"proposals": {
            "a": {"symbol": "AAPL", "status": "PENDING", "entry_price": 200, "expires_at_utc": later},
            "b": {"symbol": "MSFT", "status": "PENDING", "entry_price": 400, "expires_at_utc": earlier},
            "c": {"symbol": "NVDA", "status": "APPROVED", "entry_price": 150, "expires_at_utc": later}}}
        self.assertEqual([p["symbol"] for p in sch.waiting_proposals(reg, now)], ["AAPL"])
        with patch.object(sch, "is_trading_day", return_value=True), \
             patch.object(sch, "is_market_open", return_value=True), \
             patch("app.proposal_store.load_registry", return_value=reg), \
             patch.object(sch, "datetime") as dt, patch.object(sch, "_notify") as notify:
            dt.now.return_value = now
            sch.approval_reminder()
        self.assertIn("AAPL @ 200.00", notify.call_args.args[0])


class LivePrice(unittest.TestCase):
    def test_live_quote_replaces_bar_and_delayed_is_labelled(self):
        from unittest.mock import MagicMock
        from app.proposals_runner import live_price_check
        ib = MagicMock()
        ib.get_market_quote.return_value = {"price": 101.5, "source": "LIVE_OR_BEST_AVAILABLE"}
        ind = {"current_price": 100.0}
        self.assertEqual(live_price_check(ib, "AAPL", ind), "real-time price 101.50")
        self.assertEqual(ind["current_price"], 101.5)
        ib.get_market_quote.return_value = {"price": 99.0, "source": "DELAYED"}
        ind = {"current_price": 100.0}
        self.assertIn("DELAYED", live_price_check(ib, "AAPL", ind))
        self.assertEqual(ind["current_price"], 100.0)


if __name__ == "__main__":
    unittest.main()
