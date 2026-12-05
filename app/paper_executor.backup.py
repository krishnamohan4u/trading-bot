# app/paper_executor.py

import logging
import threading
import time
from dataclasses import dataclass
from typing import Optional, Tuple, List

from ibapi.client import EClient
from ibapi.wrapper import EWrapper
from ibapi.contract import Contract
from ibapi.order import Order

from .proposal_store import (
    load_registry,
    mark_proposal_transmitted,
    update_paper_order_lifecycle,
)


logger = logging.getLogger(__name__)


@dataclass
class ExecutionResult:
    proposal_id: str
    symbol: str
    order_id: Optional[int]
    status: str
    detail: str
    lifecycle_status: str = "UNKNOWN"
    filled_quantity: float = 0.0
    remaining_quantity: float = 0.0
    avg_fill_price: float = 0.0


class PaperExecutor(EWrapper, EClient):
    def __init__(self):
        EClient.__init__(self, self)
        self.next_order_id = None
        self.order_status = {}

    def nextValidId(self, orderId: int):
        self.next_order_id = orderId

    def orderStatus(self, orderId, status, filled, remaining, avgFillPrice, permId, parentId, lastFillPrice, clientId, whyHeld, mktCapPrice):
        self.order_status[orderId] = {
            "status": status,
            "filled": filled,
            "remaining": remaining,
            "avgFillPrice": avgFillPrice,
            "permId": permId,
            "whyHeld": whyHeld,
        }


def build_contract(symbol: str) -> Contract:
    c = Contract()
    c.symbol = symbol
    c.secType = "STK"
    c.exchange = "SMART"
    c.currency = "USD"
    c.primaryExchange = "ARCA"  # generic primary exchange for many US ETFs/stocks
    return c


def build_order(proposal: dict, transmit: bool = False) -> Order:
    """
    Build either a normal paper limit order or an explicitly flagged,
    one-share paper market-order fill test.

    A normal proposal remains a BUY limit order. A market order is allowed
    only when the saved proposal explicitly has paper_fill_test=True.
    """
    o = Order()
    o.action = "BUY"
    o.totalQuantity = int(proposal["size"])
    o.transmit = transmit

    # Required workaround for newer IBKR Gateway/TWS versions.
    o.eTradeOnly = False
    o.firmQuoteOnly = False

    # The test uses the regular session only.
    o.tif = "DAY"
    o.outsideRth = False

    if proposal.get("paper_fill_test") is True:
        if o.totalQuantity != 1:
            raise ValueError(
                "Paper fill tests are restricted to exactly one share."
            )

        o.orderType = "MKT"

        logger.warning(
            "Building explicit one-share PAPER market-order fill test for %s",
            proposal.get("symbol", "UNKNOWN"),
        )
    else:
        o.orderType = "LMT"
        o.lmtPrice = float(proposal["entry_price"])

    return o


def verify_paper_account(host: str, port: int, client_id: int) -> Tuple[bool, str, List[str]]:
    """
    Connect to IB Gateway, fetch managed accounts, and verify they are paper (DU...).
    Returns (is_paper, primary_account, all_accounts).
    """
    class VerifyWrapper(EWrapper, EClient):
        def __init__(self):
            EClient.__init__(self, self)
            self.accounts = []
            self.connected = False
            self.fatal_error = None

        def nextValidId(self, orderId: int):
            self.connected = True

        def managedAccounts(self, accountsList: str):
            self.accounts = [a for a in accountsList.split(",") if a]

        def error(self, reqId, errorCode, errorString, advancedOrderRejectJson=None):
            # Ignore informational / benign messages (data farm, connectivity info)
            if 2100 <= errorCode <= 2199:
                return
            self.fatal_error = f"Error {errorCode}: {errorString}"

    app = VerifyWrapper()
    app.connect(host, port, client_id)

    thread = threading.Thread(target=app.run, daemon=True)
    thread.start()

    # Wait up to ~5 seconds for connection + accounts
    for _ in range(50):
        if app.connected and app.accounts:
            break
        if app.fatal_error:
            break
        time.sleep(0.1)

    app.disconnect()

    if not app.connected:
        return False, "", ["Failed to connect to IB Gateway."]
    if app.fatal_error:
        return False, "", [app.fatal_error]
    if not app.accounts:
        return False, "", ["No managed accounts returned."]

    is_paper = all(acct.startswith("DU") for acct in app.accounts)
    return is_paper, app.accounts[0], app.accounts


def submit_staged_order(proposal_id: str, cfg: dict) -> ExecutionResult:
    """
    Connect to IB Gateway, verify paper account, and place a staged order
    with transmit=False. Returns the broker order ID and initial status.
    """
    registry = load_registry()
    proposal = registry["proposals"].get(proposal_id)

    if not proposal:
        return ExecutionResult(
            proposal_id,
            "",
            None,
            "NOT_FOUND",
            "Proposal not found.",
        )

    symbol = proposal.get("symbol", "")

    # Idempotency guard must come BEFORE the readiness guard.
    # Once staged, execution_status is no longer PAPER_CONFIRMATION_RECORDED.
    if proposal.get("execution_status") == "PAPER_ORDER_STAGED":
        existing_order_id = proposal.get("broker_order_id")

        return ExecutionResult(
            proposal_id,
            symbol,
            existing_order_id,
            "ALREADY_STAGED",
            (
                f"This proposal already has a staged order "
                f"(broker_order_id={existing_order_id})."
            ),
        )

    # A proposal is eligible to stage only after approval and successful
    # paper-confirmation processing.
    if (
        proposal.get("status") != "APPROVED"
        or proposal.get("execution_status") != "PAPER_CONFIRMATION_RECORDED"
    ):
        return ExecutionResult(
            proposal_id,
            symbol,
            None,
            "NOT_READY",
            (
                "Proposal must be APPROVED with "
                "execution_status=PAPER_CONFIRMATION_RECORDED before staging."
            ),
        )

    mode = cfg.get("execution_mode")
    if mode not in ("PAPER_APPROVAL_REQUIRED", "DRY_RUN"):
        return ExecutionResult(
            proposal_id,
            symbol,
            None,
            "BLOCKED",
            "execution_mode must be PAPER_APPROVAL_REQUIRED or DRY_RUN.",
        )

    broker_cfg = cfg.get("broker", {})

    host = broker_cfg.get("host", "127.0.0.1")
    port = int(broker_cfg.get("port", 4002))
    client_id = int(broker_cfg.get("client_id", 1))

    is_paper, primary_acct, all_accts = verify_paper_account(
        host,
        port,
        client_id,
    )

    if not is_paper:
        return ExecutionResult(
            proposal_id,
            symbol,
            None,
            "BLOCKED",
            (
                f"Account verification failed: {all_accts}. "
                "Must be paper (DU...)."
            ),
        )

    contract = build_contract(symbol)
    order = build_order(proposal, transmit=False)

    class StagedExecutor(EWrapper, EClient):
        def __init__(self):
            EClient.__init__(self, self)
            self.next_order_id = None
            self.order_status = None
            self.error_msg = None

        def nextValidId(self, orderId: int):
            self.next_order_id = orderId

        def orderStatus(
            self,
            orderId,
            status,
            filled,
            remaining,
            avgFillPrice,
            permId,
            parentId,
            lastFillPrice,
            clientId,
            whyHeld,
            mktCapPrice,
        ):
            self.order_status = {
                "orderId": orderId,
                "status": status,
                "filled": filled,
                "remaining": remaining,
                "avgFillPrice": avgFillPrice,
                "permId": permId,
                "whyHeld": whyHeld,
            }

        def openOrder(self, orderId, contract, order, orderState):
            pass

        def error(
            self,
            reqId,
            errorCode,
            errorString,
            advancedOrderRejectJson=None,
        ):
            if 2100 <= errorCode <= 2199:
                return

            self.error_msg = f"Error {errorCode}: {errorString}"

    app = StagedExecutor()
    app.connect(host, port, client_id)

    thread = threading.Thread(target=app.run, daemon=True)
    thread.start()

    # Wait up to 5 seconds for IB Gateway to provide an order ID.
    for _ in range(50):
        if app.next_order_id is not None or app.error_msg:
            break

        time.sleep(0.1)

    if app.error_msg:
        app.disconnect()
        return ExecutionResult(
            proposal_id,
            symbol,
            None,
            "ERROR",
            app.error_msg,
        )

    if app.next_order_id is None:
        app.disconnect()
        return ExecutionResult(
            proposal_id,
            symbol,
            None,
            "ERROR",
            "Did not receive nextValidId.",
        )

    order_id = app.next_order_id

    try:
        app.placeOrder(order_id, contract, order)

        # Wait up to 10 seconds for an order-status callback or error.
        for _ in range(100):
            if app.order_status is not None or app.error_msg:
                break

            time.sleep(0.1)

    finally:
        # Disconnect only after the status-wait loop completes.
        app.disconnect()

    if app.error_msg:
        return ExecutionResult(
            proposal_id,
            symbol,
            None,
            "ERROR",
            app.error_msg,
        )

    from .proposal_store import mark_proposal_as_staged

    mark_proposal_as_staged(proposal_id, order_id)

    if not app.order_status:
        return ExecutionResult(
            proposal_id,
            symbol,
            order_id,
            "STAGED_NO_STATUS",
            "Order placed but no status received yet; transmit=False.",
        )

    status = app.order_status.get("status", "UNKNOWN")

    return ExecutionResult(
        proposal_id,
        symbol,
        order_id,
        "STAGED",
        (
            f"Staged order placed: orderId={order_id}, "
            f"status={status}, transmit=False."
        ),
    )

def transmit_staged_paper_order(
    proposal_id: str,
    cfg: dict,
) -> ExecutionResult:
    """
    Create one new, explicitly approved, transmitted paper order.

    A prior transmit=False staged order can be session-local, so this does
    not attempt to modify it after the staging connection has ended.
    """
    registry = load_registry()
    proposal = registry.get("proposals", {}).get(proposal_id)

    if not proposal:
        return ExecutionResult(
            proposal_id,
            "",
            None,
            "NOT_FOUND",
            "Proposal not found in the local registry.",
        )

    symbol = proposal.get("symbol", "")
    staged_order_id = proposal.get("broker_order_id")

    if proposal.get("execution_status") != "PAPER_ORDER_STAGED":
        return ExecutionResult(
            proposal_id,
            symbol,
            staged_order_id,
            "NOT_STAGED",
            (
                "Only a locally staged paper order can be transmitted. "
                f"Local execution_status={proposal.get('execution_status')!r}."
            ),
        )

    if staged_order_id is None:
        return ExecutionResult(
            proposal_id,
            symbol,
            None,
            "NO_STAGED_ORDER_ID",
            "The local proposal does not have a staged broker order ID.",
        )

    if proposal.get("transmitted_at_utc"):
        return ExecutionResult(
            proposal_id,
            symbol,
            staged_order_id,
            "ALREADY_TRANSMITTED",
            "This proposal already has a recorded transmission timestamp.",
        )

    if cfg.get("execution_mode") != "PAPER_APPROVAL_REQUIRED":
        return ExecutionResult(
            proposal_id,
            symbol,
            staged_order_id,
            "BLOCKED",
            "Transmission requires execution_mode=PAPER_APPROVAL_REQUIRED.",
        )

    broker_cfg = cfg.get("broker", {})
    host = broker_cfg.get("host", "127.0.0.1")
    port = int(broker_cfg.get("port", 4002))
    base_client_id = int(broker_cfg.get("client_id", 1))
    client_id = base_client_id + 2

    is_paper, _, all_accts = verify_paper_account(host, port, client_id)

    if not is_paper:
        return ExecutionResult(
            proposal_id,
            symbol,
            staged_order_id,
            "BLOCKED",
            (
                f"Paper-account verification failed: {all_accts}. "
                "Refusing to transmit to a non-paper account."
            ),
        )

    contract = build_contract(symbol)
    order = build_order(proposal, transmit=True)

    class TransmitExecutor(EWrapper, EClient):
        def __init__(self):
            EClient.__init__(self, self)
            self.next_order_id = None
            self.order_status = None
            self.error_msg = None

        def nextValidId(self, orderId: int):
            self.next_order_id = orderId

        def orderStatus(
            self,
            orderId,
            status,
            filled,
            remaining,
            avgFillPrice,
            permId,
            parentId,
            lastFillPrice,
            clientId,
            whyHeld,
            mktCapPrice,
        ):
            self.order_status = {
                "orderId": orderId,
                "status": status,
                "filled": filled,
                "remaining": remaining,
                "avgFillPrice": avgFillPrice,
                "permId": permId,
                "whyHeld": whyHeld,
            }

        def error(
            self,
            reqId,
            errorCode,
            errorString,
            advancedOrderRejectJson=None,
        ):
            if 2100 <= errorCode <= 2199:
                return

            if (
                errorCode == 399
                and "will not be placed at the exchange until"
                in errorString.lower()
            ):
                logger.warning(
                    "Paper order accepted but queued for regular session. "
                    "orderId=%s detail=%s",
                    reqId,
                    errorString,
                )
                return

            self.error_msg = f"Error {errorCode}: {errorString}"

    app = TransmitExecutor()
    app.connect(host, port, client_id)

    thread = threading.Thread(target=app.run, daemon=True)
    thread.start()

    try:
        for _ in range(50):
            if app.next_order_id is not None or app.error_msg:
                break
            time.sleep(0.1)

        if app.error_msg:
            return ExecutionResult(
                proposal_id,
                symbol,
                staged_order_id,
                "ERROR",
                app.error_msg,
            )

        if app.next_order_id is None:
            return ExecutionResult(
                proposal_id,
                symbol,
                staged_order_id,
                "ERROR",
                "Did not receive nextValidId for paper transmission.",
            )

        transmitted_order_id = app.next_order_id
        app.placeOrder(transmitted_order_id, contract, order)

        for _ in range(100):
            if app.order_status is not None or app.error_msg:
                break
            time.sleep(0.1)

    finally:
        app.disconnect()

    if app.error_msg:
        return ExecutionResult(
            proposal_id,
            symbol,
            staged_order_id,
            "ERROR",
            app.error_msg,
        )

    broker_status = (
        app.order_status.get("status", "UNKNOWN")
        if app.order_status
        else "UNKNOWN"
    )
    lifecycle_status = map_gateway_order_status(broker_status)
    filled = (
        float(app.order_status.get("filled") or 0)
        if app.order_status
        else 0.0
    )
    remaining = (
        float(app.order_status.get("remaining") or 0)
        if app.order_status
        else float(proposal.get("size") or 0)
    )
    avg_fill = (
        float(app.order_status.get("avgFillPrice") or 0)
        if app.order_status
        else 0.0
    )

    detail = (
        "New explicit paper transmit order placed: "
        f"orderId={transmitted_order_id}, "
        f"status={broker_status}, transmit=True. "
        f"Original staged orderId={staged_order_id} was not modified."
    )

    mark_proposal_transmitted(
        proposal_id=proposal_id,
        broker_order_id=transmitted_order_id,
        broker_status=broker_status,
    )

    update_paper_order_lifecycle(
        proposal_id=proposal_id,
        lifecycle_status=lifecycle_status,
        broker_status=broker_status,
        filled_quantity=filled,
        remaining_quantity=remaining,
        avg_fill_price=avg_fill,
        detail=detail,
    )

    return ExecutionResult(
        proposal_id,
        symbol,
        transmitted_order_id,
        "TRANSMITTED",
        detail,
        lifecycle_status=lifecycle_status,
        filled_quantity=filled,
        remaining_quantity=remaining,
        avg_fill_price=avg_fill,
    )

def map_gateway_order_status(status: str) -> str:
    status = (status or "").upper()

    if status in {"FILLED"}:
        return "PAPER_ORDER_FILLED"

    if status in {"PARTIALLY_FILLED", "PARTIAL_FILLED"}:
        return "PAPER_ORDER_PARTIALLY_FILLED"

    if status in {"CANCELLED", "CANCELED"}:
        return "PAPER_ORDER_CANCELED"

    if status in {"INACTIVE", "REJECTED", "API_REJECTED"}:
        return "PAPER_ORDER_REJECTED"

    if status in {"SUBMITTED", "PRESUBMITTED"}:
        return "PAPER_ORDER_SUBMITTED"

    if status in {"ACCEPTED", "PENDING_SUBMIT", "PRE_SUBMITTED"}:
        return "PAPER_ORDER_ACCEPTED"

    return "PAPER_ORDER_ACTIVE"

def get_live_staged_order_status(
    proposal_id: str,
    cfg: dict,
) -> ExecutionResult:
    """
    Read-only reconciliation against the currently connected IB Gateway
    session. It does not place, modify, transmit, or cancel any order.

    It requests open orders and tries to match the locally recorded
    broker_order_id for the given staged proposal.
    """
    registry = load_registry()
    proposal = registry.get("proposals", {}).get(proposal_id)

    if not proposal:
        return ExecutionResult(
            proposal_id,
            "",
            None,
            "NOT_FOUND",
            "Proposal not found in the local registry.",
        )

    symbol = proposal.get("symbol", "")
    broker_order_id = proposal.get("broker_order_id")

    if proposal.get("execution_status") not in {
    "PAPER_ORDER_STAGED",
    "PAPER_ORDER_SUBMITTED",
    "PAPER_ORDER_ACCEPTED",
    "PAPER_ORDER_ACTIVE",
    "PAPER_ORDER_PARTIALLY_FILLED",
     }:
        return ExecutionResult(
            proposal_id,
            symbol,
            broker_order_id,
            "NOT_STAGED",
            (
                "This proposal is not in a trackable paper-order state.  "
                f"Local execution_status={proposal.get('execution_status')!r}."
            ),
        )

    if broker_order_id is None:
        return ExecutionResult(
            proposal_id,
            symbol,
            None,
            "NO_BROKER_ORDER_ID",
            "The local staged proposal does not have a broker_order_id.",
        )

    broker_cfg = cfg.get("broker", {})
    host = broker_cfg.get("host", "127.0.0.1")
    port = int(broker_cfg.get("port", 4002))

    # Use a different client ID from the staging client so the read-only
    # reconciliation connection does not conflict with the order client.
    base_client_id = int(broker_cfg.get("client_id", 1))
    client_id = base_client_id + 1

    is_paper, primary_acct, all_accts = verify_paper_account(
        host,
        port,
        client_id,
    )

    if not is_paper:
        return ExecutionResult(
            proposal_id,
            symbol,
            broker_order_id,
            "BLOCKED",
            (
                f"Paper-account verification failed: {all_accts}. "
                "Refusing to query a non-paper account."
            ),
        )

    class OpenOrdersReader(EWrapper, EClient):
        def __init__(self):
            EClient.__init__(self, self)
            self.connected = False
            self.open_orders = {}
            self.error_msg = None
            self.done = False

        def nextValidId(self, orderId: int):
            self.connected = True

        def openOrder(self, orderId, contract, order, orderState):
            self.open_orders[orderId] = {
                "symbol": getattr(contract, "symbol", ""),
                "action": getattr(order, "action", ""),
                "order_type": getattr(order, "orderType", ""),
                "quantity": getattr(order, "totalQuantity", None),
                "limit_price": getattr(order, "lmtPrice", None),
                "transmit": getattr(order, "transmit", None),
                "order_state_status": getattr(orderState, "status", ""),
            }

        def orderStatus(
            self,
            orderId,
            status,
            filled,
            remaining,
            avgFillPrice,
            permId,
            parentId,
            lastFillPrice,
            clientId,
            whyHeld,
            mktCapPrice,
        ):
            current = self.open_orders.setdefault(orderId, {})
            current["status"] = status
            current["filled"] = filled
            current["remaining"] = remaining
            current["avg_fill_price"] = avgFillPrice
            current["why_held"] = whyHeld

        def openOrderEnd(self):
            self.done = True

        def error(
            self,
            reqId,
            errorCode,
            errorString,
            advancedOrderRejectJson=None,
        ):
            # Ignore normal IB Gateway connectivity / farm messages.
            if 2100 <= errorCode <= 2199:
                return

            self.error_msg = f"Error {errorCode}: {errorString}"

    app = OpenOrdersReader()
    app.connect(host, port, client_id)

    thread = threading.Thread(target=app.run, daemon=True)
    thread.start()

    try:
        # Wait up to 5 seconds to establish the API session.
        for _ in range(50):
            if app.connected or app.error_msg:
                break
            time.sleep(0.1)

        if app.error_msg:
            return ExecutionResult(
                proposal_id,
                symbol,
                broker_order_id,
                "ERROR",
                app.error_msg,
            )

        if not app.connected:
            return ExecutionResult(
                proposal_id,
                symbol,
                broker_order_id,
                "ERROR",
                "Could not establish the read-only IB Gateway API session.",
            )

        # Read-only API request. Does not change order state.
        app.reqOpenOrders()

        # Wait up to 5 seconds for openOrderEnd().
        for _ in range(50):
            if app.done or app.error_msg:
                break
            time.sleep(0.1)

        if app.error_msg:
            return ExecutionResult(
                proposal_id,
                symbol,
                broker_order_id,
                "ERROR",
                app.error_msg,
            )

    finally:
        app.disconnect()

    gateway_order = app.open_orders.get(broker_order_id)

    if not gateway_order:
        return ExecutionResult(
            proposal_id,
            symbol,
            broker_order_id,
            "NOT_FOUND_IN_CURRENT_SESSION",
            (
                "No matching order was returned by the current IB Gateway "
                "session. An untransmitted transmit=False order can be "
                "session-local or may no longer be held after a Gateway restart."
            ),
        )

    live_status = (
        gateway_order.get("status")
        or gateway_order.get("order_state_status")
        or "UNKNOWN"
    )

    lifecycle_status = map_gateway_order_status(live_status)
    filled = float(gateway_order.get("filled") or 0)
    remaining = float(gateway_order.get("remaining") or 0)
    avg_fill = float(gateway_order.get("avg_fill_price") or 0)

    detail = (
        f"Gateway returned order {broker_order_id}: "
        f"symbol={gateway_order.get('symbol')}, "
        f"action={gateway_order.get('action')}, "
        f"type={gateway_order.get('order_type')}, "
        f"quantity={gateway_order.get('quantity')}, "
        f"limit_price={gateway_order.get('limit_price')}, "
        f"status={live_status}, "
        f"transmit={gateway_order.get('transmit')}."
    )

    update_paper_order_lifecycle(
        proposal_id=proposal_id,
        lifecycle_status=lifecycle_status,
        broker_status=live_status,
        filled_quantity=filled,
        remaining_quantity=remaining,
        avg_fill_price=avg_fill,
        detail=detail,
    )

    return ExecutionResult(
        proposal_id,
        symbol,
        broker_order_id,
        "FOUND",
        detail,
        lifecycle_status=lifecycle_status,
        filled_quantity=filled,
        remaining_quantity=remaining,
        avg_fill_price=avg_fill,
    )