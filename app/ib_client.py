from ib_insync import IB, Stock, Order, MarketOrder, LimitOrder, util
import logging

logger = logging.getLogger(__name__)

class IBClient:
    def __init__(self, host: str, port: int, client_id: int):
        self.host = host
        self.port = port
        self.client_id = client_id
        self.ib = IB()

    def connect(self):
        logger.info(f"Connecting to IB Gateway at {self.host}:{self.port} (clientId={self.client_id})")
        self.ib.connect(host=self.host, port=self.port, clientId=self.client_id, readonly=False)
        logger.info("Connected to IB Gateway")

    def disconnect(self):
        logger.info("Disconnecting from IB Gateway")
        self.ib.disconnect()

    def is_connected(self) -> bool:
        return self.ib.isConnected()

    def get_stock_contract(self, symbol: str, primary_exchange: str = "SMART", currency: str = "USD"):
        return Stock(symbol, exchange=primary_exchange, currency=currency)

    def request_market_data(self, contract):
        # Returns a Ticker object with bid, ask, last, etc.
        return self.ib.reqMktData(contract, "", False, False)

    def request_historical_bars(self, contract, duration: str = "200 D", bar_size: str = "1 day"):
        bars = self.ib.reqHistoricalData(
            contract,
            endDateTime="",
            durationStr=duration,
            barSizeSetting=bar_size,
            whatToShow="TRADES",
            useRTH=True,
            formatDate=1
        )
        return bars

    def place_order(self, contract, order: Order):
        if not self.is_connected():
            raise RuntimeError("Not connected to IB Gateway")
        trade = self.ib.placeOrder(contract, order)
        return trade

    def get_account_value(self, key: str = "NetLiquidation"):
        for av in self.ib.accountValues():
            if av.tag == key:
                return float(av.value) if av.value else 0.0
        return 0.0

    def get_positions(self):
        return self.ib.positions()
