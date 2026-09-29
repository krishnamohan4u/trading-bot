from ib_insync import Stock, LimitOrder, MarketOrder
from typing import Dict, Any
import logging

logger = logging.getLogger(__name__)

def create_limit_buy_order(symbol: str, quantity: int, limit_price: float, ib_client):
    contract = ib_client.get_stock_contract(symbol)
    order = LimitOrder(action="BUY", totalQuantity=quantity, lmtPrice=limit_price)
    return contract, order

def create_market_buy_order(symbol: str, quantity: int, ib_client):
    contract = ib_client.get_stock_contract(symbol)
    order = MarketOrder(action="BUY", totalQuantity=quantity)
    return contract, order

def submit_order_and_track(contract, order, ib_client, proposal_id: str):
    trade = ib_client.place_order(contract, order)
    logger.info(f"Order placed for proposal {proposal_id}: {order}")
    return trade
