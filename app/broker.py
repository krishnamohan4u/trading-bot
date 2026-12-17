"""Order placement through IB Gateway (paper accounts only).

Every connection verifies that all managed accounts are paper accounts (IDs
starting with "DU") before any order is placed, modified or cancelled.
"""
import logging
import uuid
from contextlib import contextmanager
from typing import Optional

from ib_insync import IB, LimitOrder, MarketOrder, Stock, StopOrder

from .symbols import from_ib, to_ib

logger = logging.getLogger(__name__)

# Client IDs: scan = base, preflight = base+10, broker = base+20, monitor = base+30.
BROKER_CLIENT_OFFSET = 20
MONITOR_CLIENT_OFFSET = 30


class NotPaperAccount(RuntimeError):
    pass


@contextmanager
def trading_session(cfg: dict, offset: int = BROKER_CLIENT_OFFSET):
    broker = cfg["broker"]
    ib = IB()
    ib.connect(
        broker["host"],
        int(broker["port"]),
        clientId=int(broker["client_id"]) + offset,
        readonly=False,
        timeout=15,
    )
    try:
        accounts = ib.managedAccounts()
        if not accounts or not all(a.startswith("DU") for a in accounts):
            raise NotPaperAccount(f"Refusing to trade: accounts {accounts} are not paper (DU...).")
        yield ib
    finally:
        ib.disconnect()


def stock(ib: IB, symbol: str) -> Stock:
    contract = Stock(to_ib(symbol), "SMART", "USD")
    qualified = ib.qualifyContracts(contract)
    if not qualified:
        raise ValueError(f"Could not qualify contract for {symbol}.")
    return qualified[0]


def place_bracket(
    ib: IB,
    symbol: str,
    quantity: int,
    entry: float,
    stop: float,
    target: Optional[float],
) -> dict:
    """Limit buy (DAY) with a GTC stop-loss child and an optional GTC take-profit child.

    IBKR treats the children as one-cancels-other: when one fills the other is
    cancelled. Nothing reaches the market until the last child is sent.
    """
    entry, stop = round(entry, 2), round(stop, 2)
    target = round(target, 2) if target else None
    if not (0 < stop < entry) or (target is not None and target <= entry) or quantity <= 0:
        raise ValueError(f"Invalid bracket: qty={quantity} stop={stop} entry={entry} target={target}")

    contract = stock(ib, symbol)
    parent = LimitOrder("BUY", quantity, entry, orderId=ib.client.getReqId(), transmit=False, tif="DAY")
    children = []
    if target is not None:
        children.append(LimitOrder("SELL", quantity, target, orderId=ib.client.getReqId(),
                                   parentId=parent.orderId, transmit=False, tif="GTC"))
    children.append(StopOrder("SELL", quantity, stop, orderId=ib.client.getReqId(),
                              parentId=parent.orderId, transmit=True, tif="GTC"))
    orders = [parent, *children]

    trades = [ib.placeOrder(contract, order) for order in orders]
    ib.sleep(2)

    errors = [
        f"{t.order.orderType} {t.orderStatus.status}: {msg.message}"
        for t in trades
        for msg in t.log
        if getattr(msg, "errorCode", 0) and msg.errorCode not in (399, 2109)  # 399 = queued until open
    ]
    queued = any(getattr(msg, "errorCode", 0) == 399 for t in trades for msg in t.log)
    statuses = {t.order.orderType: t.orderStatus.status for t in trades}
    rejected = any(s in ("Cancelled", "ApiCancelled", "Inactive") for s in statuses.values())

    return {
        "parent_id": parent.orderId,
        "take_profit_id": children[0].orderId if target is not None else None,
        "stop_id": children[-1].orderId,
        "statuses": statuses,
        "errors": errors,
        "queued": queued,
        "ok": not rejected,
    }


def protect_position(
    ib: IB,
    symbol: str,
    quantity: int,
    stop: float,
    target: Optional[float],
) -> dict:
    """GTC stop (and optional take-profit) for an existing long position, OCA-linked."""
    contract = stock(ib, symbol)
    oca = f"protect-{symbol}-{uuid.uuid4().hex[:8]}"
    orders = [StopOrder("SELL", quantity, round(stop, 2))]
    if target:
        orders.append(LimitOrder("SELL", quantity, round(target, 2)))
    for o in orders:
        o.tif = "GTC"
        o.ocaGroup = oca
        o.ocaType = 1  # cancel the rest when one fills
    trades = [ib.placeOrder(contract, o) for o in orders]
    ib.sleep(2)
    return {
        "stop_id": trades[0].order.orderId,
        "target_id": trades[1].order.orderId if target else None,
        "statuses": [t.orderStatus.status for t in trades],
    }


def cancel_symbol_orders(ib: IB, symbol: str) -> int:
    count = 0
    for trade in ib.openTrades():
        if from_ib(trade.contract.symbol) == symbol.upper():
            ib.cancelOrder(trade.order)
            count += 1
    if count:
        ib.sleep(2)
    return count


def close_position(ib: IB, symbol: str, quantity: int) -> dict:
    """Cancel the symbol's open orders, then sell the position at market."""
    cancelled = cancel_symbol_orders(ib, symbol)
    contract = stock(ib, symbol)
    order = MarketOrder("SELL", quantity)
    order.tif = "DAY"
    trade = ib.placeOrder(contract, order)
    ib.sleep(3)
    return {"order_id": order.orderId, "status": trade.orderStatus.status, "cancelled": cancelled}


def modify_stop(ib: IB, trade, new_stop: float) -> None:
    trade.order.auxPrice = round(new_stop, 2)
    ib.placeOrder(trade.contract, trade.order)
    ib.sleep(1)
