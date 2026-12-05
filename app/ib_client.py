import logging
import math
from typing import Optional

from ib_insync import IB, Stock

logger = logging.getLogger(__name__)


class IBClient:
    def __init__(self, host: str, port: int, client_id: int):
        self.host = host
        self.port = port
        self.client_id = client_id
        self.ib = IB()

    def connect(self) -> None:
        logger.info(
            "Connecting read-only to IB Gateway at %s:%s (clientId=%s)",
            self.host,
            self.port,
            self.client_id,
        )
        self.ib.connect(
            host=self.host,
            port=self.port,
            clientId=self.client_id,
            readonly=True,
        )
        logger.info("Connected to IB Gateway in read-only mode")

    def disconnect(self) -> None:
        if self.ib.isConnected():
            logger.info("Disconnecting from IB Gateway")
            self.ib.disconnect()

    def is_connected(self) -> bool:
        return self.ib.isConnected()

    def get_stock_contract(
        self,
        symbol: str,
        primary_exchange: str = "SMART",
        currency: str = "USD",
    ):
        return Stock(symbol, exchange=primary_exchange, currency=currency)

    def qualify_contract(self, contract):
        qualified = self.ib.qualifyContracts(contract)

        if not qualified:
            raise RuntimeError(
                f"Could not qualify contract for {getattr(contract, 'symbol', '?')}."
            )

        return qualified[0]

    def _valid_price(self, value) -> Optional[float]:
        try:
            price = float(value)
        except (TypeError, ValueError):
            return None

        if math.isfinite(price) and price > 0:
            return price

        return None

    def _price_from_ticker(self, ticker) -> Optional[float]:
        values = [
            getattr(ticker, "last", None),
            getattr(ticker, "close", None),
        ]

        market_price = getattr(ticker, "marketPrice", None)

        if callable(market_price):
            values.append(market_price())

        for value in values:
            price = self._valid_price(value)

            if price is not None:
                return price

        return None

    def get_market_quote(
        self,
        contract,
        wait_seconds: float = 2.0,
        allow_delayed: bool = True,
    ) -> Optional[dict]:
        self.ib.reqMarketDataType(1)
        ticker = self.ib.reqMktData(contract, "", False, False)
        self.ib.sleep(wait_seconds)

        price = self._price_from_ticker(ticker)
        self.ib.cancelMktData(contract)

        if price is not None:
            return {
                "price": price,
                "source": "LIVE_OR_BEST_AVAILABLE",
                "market_data_type_requested": 1,
            }

        if not allow_delayed:
            return None

        self.ib.reqMarketDataType(3)
        delayed_ticker = self.ib.reqMktData(contract, "", False, False)
        self.ib.sleep(wait_seconds)

        delayed_price = self._price_from_ticker(delayed_ticker)
        self.ib.cancelMktData(contract)

        if delayed_price is None:
            return None

        return {
            "price": delayed_price,
            "source": "DELAYED",
            "market_data_type_requested": 3,
        }

    def request_historical_bars(
        self,
        contract,
        duration: str = "200 D",
        bar_size: str = "1 day",
    ):
        return self.ib.reqHistoricalData(
            contract,
            endDateTime="",
            durationStr=duration,
            barSizeSetting=bar_size,
            whatToShow="TRADES",
            useRTH=True,
            formatDate=1,
        )

    def get_account_value(self, key: str = "NetLiquidation") -> float:
        for account_value in self.ib.accountValues():
            if account_value.tag == key:
                try:
                    return float(account_value.value)
                except (TypeError, ValueError):
                    return 0.0

        return 0.0

    def get_daily_pnl(self, wait_seconds: float = 5.0) -> Optional[float]:
        accounts = self.ib.managedAccounts()

        if len(accounts) != 1:
            return None

        pnl = self.ib.reqPnL(accounts[0])

        try:
            waited = 0.0
            while waited < wait_seconds:
                self.ib.sleep(0.25)
                waited += 0.25
                value = pnl.dailyPnL
                # IBKR uses NaN or a huge sentinel for "not available".
                if value is not None and math.isfinite(value) and abs(value) < 1e300:
                    return float(value)
            return None
        finally:
            self.ib.cancelPnL(accounts[0])

    def occupied_symbols(self) -> set:
        symbols = {
            p.contract.symbol.upper()
            for p in self.get_positions()
            if float(p.position or 0) != 0
        }
        return symbols | {t.contract.symbol.upper() for t in self.get_open_trades()}

    def get_positions(self):
        return self.ib.positions()

    def get_open_trades(self):
        return self.ib.openTrades()

    def has_open_position(self, symbol: str) -> bool:
        normalized_symbol = symbol.upper()

        for position in self.get_positions():
            position_symbol = getattr(position.contract, "symbol", "").upper()
            position_size = float(getattr(position, "position", 0) or 0)

            if position_symbol == normalized_symbol and position_size != 0:
                return True

        return False

    def has_open_order(self, symbol: str) -> bool:
        normalized_symbol = symbol.upper()

        for trade in self.get_open_trades():
            order_symbol = getattr(trade.contract, "symbol", "").upper()

            if order_symbol == normalized_symbol:
                return True

        return False
