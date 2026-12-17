import logging
import sys
import unittest
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

from app import logsetup
from app.ib_client import IBClient
from app.paper_executor import build_contract
from app.symbols import from_ib, to_ib

FAKE_TOKEN = "1234567890:" + "Xy" * 17 + "z"  # made up, same shape as a real one


class Symbols(unittest.TestCase):
    def test_share_class_spelling(self):
        self.assertEqual((to_ib("brk-b"), from_ib("BRK B"), to_ib("AAPL"), from_ib("csco")),
                         ("BRK B", "BRK-B", "AAPL", "CSCO"))
        self.assertEqual(build_contract("BRK-B").symbol, "BRK B")

    def test_ibkr_positions_match_the_bot_spelling(self):
        client = IBClient("x", 1, 1)
        client.ib = MagicMock()
        client.ib.positions.return_value = [NS(contract=NS(symbol="BRK B"), position=10)]
        client.ib.openTrades.return_value = []
        self.assertEqual(client.get_stock_contract("BRK-B").symbol, "BRK B")
        self.assertTrue(client.has_open_position("BRK-B"))
        self.assertEqual(client.occupied_symbols(), {"BRK-B"})


class TokenRedaction(unittest.TestCase):
    def test_token_is_hidden_in_messages_and_tracebacks(self):
        fmt = logsetup.RedactingFormatter("%(message)s")
        try:
            raise ConnectionError(f"Max retries for url: /bot{FAKE_TOKEN}/getUpdates?offset=1")
        except ConnectionError as exc:
            record = logging.LogRecord("t", logging.ERROR, __file__, 1, "Telegram polling error: %s", (exc,),
                                       sys.exc_info())
        text = fmt.format(record)
        self.assertNotIn(FAKE_TOKEN.split(":")[1], text)
        self.assertIn("bot<token hidden>/getUpdates", text)
        self.assertIn("Traceback", text)


if __name__ == "__main__":
    unittest.main()
