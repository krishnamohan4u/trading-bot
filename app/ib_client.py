import logging
import math
from typing import Optional

from ib_insync import IB, Stock

from .symbols import from_ib, to_ib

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
        return Stock(to_ib(symbol), exchange=primary_exchange, currency=currency)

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

    def base_currency(self) -> str:
        for account_value in self.ib.accountValues():
            if account_value.tag == "NetLiquidation" and account_value.currency:
                return account_value.currency.upper()
        return "USD"

    def usd_per_base(self) -> Optional[float]:
        """USD value of one unit of the account's base currency (1.0 for USD accounts)."""
        if getattr(self, "_usd_per_base", None) is not None:
            return self._usd_per_base

        base = self.base_currency()
        if base == "USD":
            self._usd_per_base = 1.0
            return 1.0

        from ib_insync import Forex

        try:
            bars = self.ib.reqHistoricalData(
                Forex(f"USD{base}"),
                endDateTime="",
                durationStr="5 D",
                barSizeSetting="1 day",
                whatToShow="MIDPOINT",
                useRTH=True,
            )
        except Exception as exc:
            logger.error("Could not fetch USD%s rate: %s", base, exc)
            return None

        if not bars or not bars[-1].close or bars[-1].close <= 0:
            logger.error("No USD%s rate available", base)
            return None

        self._usd_per_base = 1.0 / float(bars[-1].close)
        logger.info("Account base currency %s; USD%s=%.4f", base, base, bars[-1].close)
        return self._usd_per_base

    def get_account_value(self, key: str = "NetLiquidation") -> float:
        """Account value in USD. IBKR reports it in the account's base currency."""
        for account_value in self.ib.accountValues():
            if account_value.tag == key:
                try:
                    value = float(account_value.value)
                except (TypeError, ValueError):
                    return 0.0
                rate = self.usd_per_base()
                # Unknown rate: return 0 so callers treat the value as unavailable.
                return value * rate if rate else 0.0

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
                    rate = self.usd_per_base()
                    return float(value) * rate if rate else None
            return None
        finally:
            self.ib.cancelPnL(accounts[0])

    def occupied_symbols(self, exclude: set = frozenset()) -> set:
        """Symbols with a position or open order, minus allocator holdings (core, T-bills)."""
        symbols = {
            from_ib(p.contract.symbol)
            for p in self.get_positions()
            if float(p.position or 0) != 0
        }
        symbols |= {from_ib(t.contract.symbol) for t in self.get_open_trades()}
        return symbols - {s.upper() for s in exclude}

    def holdings_value(self, symbols: set) -> float:
        """Market value (USD) of positions in `symbols` (US-listed, so already USD)."""
        wanted = {s.upper() for s in symbols}
        return sum(
            abs(float(it.marketValue))  # GrossPositionValue counts sold options as positive too
            for it in self.ib.portfolio()
            if from_ib(it.contract.symbol) in wanted
        )

    def get_positions(self):
        return self.ib.positions()

    def get_open_trades(self):
        """Every working order on the account, including other connections and manual orders."""
        self.ib.reqAllOpenOrders()
        return self.ib.openTrades()

    def has_open_position(self, symbol: str) -> bool:
        normalized_symbol = from_ib(symbol)

        for position in self.get_positions():
            position_symbol = from_ib(getattr(position.contract, "symbol", ""))
            position_size = float(getattr(position, "position", 0) or 0)

            if position_symbol == normalized_symbol and position_size != 0:
                return True

        return False

    def has_open_order(self, symbol: str) -> bool:
        normalized_symbol = from_ib(symbol)

        for trade in self.get_open_trades():
            order_symbol = from_ib(getattr(trade.contract, "symbol", ""))

            if order_symbol == normalized_symbol:
                return True

        return False
