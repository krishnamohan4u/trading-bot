import logging
import threading
import time
from dataclasses import dataclass
from typing import List, Optional, Tuple

from ibapi.client import EClient
from ibapi.contract import Contract
from ibapi.order import Order
from ibapi.wrapper import EWrapper

from .paper_preflight import run_paper_preflight
from .proposal_store import (
    load_registry,
    mark_proposal_as_staged,
    mark_proposal_transmitted,
    save_paper_preflight_result,
    update_paper_order_lifecycle,
)

logger = logging.getLogger(__name__)

TRACKABLE_PAPER_STATUSES = {
    "PAPER_ORDER_STAGED",
    "PAPER_ORDER_SUBMITTED",
    "PAPER_ORDER_ACCEPTED",
    "PAPER_ORDER_ACTIVE",
    "PAPER_ORDER_PARTIALLY_FILLED",
}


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


def build_contract(symbol: str) -> Contract:
    from .symbols import to_ib

    contract = Contract()
    contract.symbol = to_ib(symbol)
    contract.secType = "STK"
    contract.exchange = "SMART"
    contract.currency = "USD"
    return contract


def build_order(proposal: dict, transmit: bool = False) -> Order:
    """Build the parent BUY limit order (always LMT, never market)."""
    order = Order()
    order.action = "BUY"
    order.orderType = "LMT"
    order.totalQuantity = int(proposal["size"])
    order.lmtPrice = round(float(proposal["entry_price"]), 2)
    order.transmit = transmit
    order.eTradeOnly = False
    order.firmQuoteOnly = False
    order.tif = "DAY"
    order.outsideRth = False
    return order


def build_stop_order(proposal: dict, parent_id: int) -> Order:
    """Protective sell stop, attached to the buy order as a bracket child."""
    entry = round(float(proposal["entry_price"]), 2)
    stop = round(float(proposal["stop_price"]), 2)

    if not 0 < stop < entry:
        raise ValueError(f"Invalid stop {stop} for entry {entry}.")

    o = Order()
    o.action = "SELL"
    o.orderType = "STP"
    o.totalQuantity = int(proposal["size"])
    o.auxPrice = stop
    o.parentId = parent_id
    o.tif = "GTC"  # protection must outlive the entry day
    o.transmit = False
    o.eTradeOnly = False
    o.firmQuoteOnly = False
    return o


def verify_paper_account(host: str, port: int, client_id: int) -> Tuple[bool, str, List[str]]:
    """
    Connect to IB Gateway, obtain managed accounts, and permit only
    paper accounts whose IDs begin with DU.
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
            self.accounts = [
                account for account in accountsList.split(",") if account
            ]

        def error(
            self,
            reqId,
            errorCode,
            errorString,
            advancedOrderRejectJson=None,
        ):
            if 2100 <= errorCode <= 2199:
                return
            self.fatal_error = f"Error {errorCode}: {errorString}"

    app = VerifyWrapper()
    app.connect(host, port, client_id)

    thread = threading.Thread(target=app.run, daemon=True)
    thread.start()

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

    is_paper = all(account.startswith("DU") for account in app.accounts)
    return is_paper, app.accounts[0], app.accounts


def submit_staged_order(
    proposal_id: str,
    cfg: dict,
) -> ExecutionResult:
    """
    Place a paper order with transmit=False. It is intentionally untransmitted.
    """
    registry = load_registry()
    proposal = registry.get("proposals", {}).get(proposal_id)

    if not proposal:
        return ExecutionResult(
            proposal_id,
            "",
            None,
            "NOT_FOUND",
            "Proposal not found.",
        )

    symbol = proposal.get("symbol", "")

    if proposal.get("execution_status") == "PAPER_ORDER_STAGED":
        existing_order_id = proposal.get("broker_order_id")
        return ExecutionResult(
            proposal_id,
            symbol,
            existing_order_id,
            "ALREADY_STAGED",
            (
                "This proposal already has a staged order "
                f"(broker_order_id={existing_order_id})."
            ),
        )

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

    # Always re-run the preflight here: this is the only path to the broker,
    # and an earlier result may be failed or stale.
    preflight = run_paper_preflight(proposal_id, cfg)
    save_paper_preflight_result(proposal_id, preflight)

    if not preflight.get("passed"):
        failed = "; ".join(
            f"{c['name']}: {c['detail']}"
            for c in preflight.get("checks", [])
            if not c["passed"]
        )
        return ExecutionResult(
            proposal_id,
            symbol,
            None,
            "BLOCKED",
            f"Preflight failed. {failed}",
        )

    from .allocator import purchase_block_reason

    reason = purchase_block_reason(cfg, float(proposal["entry_price"]) * int(proposal["size"]))
    if reason:
        return ExecutionResult(proposal_id, symbol, None, "BLOCKED", reason)

    broker_cfg = cfg.get("broker", {})
    host = broker_cfg.get("host", "127.0.0.1")
    port = int(broker_cfg.get("port", 4002))
    client_id = int(broker_cfg.get("client_id", 1))

    is_paper, _, all_accounts = verify_paper_account(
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
                f"Account verification failed: {all_accounts}. "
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
            self.error_msg = f"Error {errorCode}: {errorString}"

    app = StagedExecutor()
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
                None,
                "ERROR",
                app.error_msg,
            )

        if app.next_order_id is None:
            return ExecutionResult(
                proposal_id,
                symbol,
                None,
                "ERROR",
                "Did not receive nextValidId.",
            )

        order_id = app.next_order_id
        stop_order_id = order_id + 1

        try:
            stop_order = build_stop_order(proposal, order_id)
        except ValueError as exc:
            return ExecutionResult(proposal_id, symbol, None, "ERROR", str(exc))

        # Record before sending, so a crash or error can never leave an
        # unrecorded order that could be staged again.
        mark_proposal_as_staged(proposal_id, order_id, stop_order_id)

        app.placeOrder(order_id, contract, order)
        app.placeOrder(stop_order_id, contract, stop_order)

        for _ in range(100):
            if app.order_status is not None or app.error_msg:
                break
            time.sleep(0.1)

        # Allow a late rejection of the stop order to arrive.
        time.sleep(1.0)

    finally:
        app.disconnect()

    if app.error_msg:
        return ExecutionResult(
            proposal_id,
            symbol,
            order_id,
            "ERROR",
            f"{app.error_msg}. Check TWS/Gateway for orders {order_id} and "
            f"{stop_order_id}; the proposal stays marked as staged.",
        )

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
            f"Staged bracket: buy orderId={order_id}, "
            f"stop orderId={stop_order_id} at {stop_order.auxPrice}, "
            f"status={status}, transmit=False."
        ),
    )


def transmit_staged_paper_order(
    proposal_id: str,
    cfg: dict,
) -> ExecutionResult:
    """
    Create one new, explicitly approved paper order with transmit=True.
    It does not attempt to alter the original session-local staged order.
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

    from .allocator import purchase_block_reason

    # The staged order itself must not count against the cash it needs.
    reason = purchase_block_reason(
        cfg, float(proposal["entry_price"]) * int(proposal["size"]), exclude=symbol)
    if reason:
        return ExecutionResult(proposal_id, symbol, staged_order_id, "BLOCKED", reason)

    broker_cfg = cfg.get("broker", {})
    host = broker_cfg.get("host", "127.0.0.1")
    port = int(broker_cfg.get("port", 4002))
    base_client_id = int(broker_cfg.get("client_id", 1))
    client_id = base_client_id + 2

    is_paper, _, all_accounts = verify_paper_account(
        host,
        port,
        client_id,
    )

    if not is_paper:
        return ExecutionResult(
            proposal_id,
            symbol,
            staged_order_id,
            "BLOCKED",
            (
                f"Paper-account verification failed: {all_accounts}. "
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

    if status == "FILLED":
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
    Read-only reconciliation. It does not place, modify, transmit,
    or cancel any order.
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
    local_execution_status = proposal.get("execution_status")

    if local_execution_status not in TRACKABLE_PAPER_STATUSES:
        return ExecutionResult(
            proposal_id,
            symbol,
            broker_order_id,
            "NOT_TRACKABLE",
            (
                "This proposal is not in a trackable paper-order state. "
                f"Local execution_status={local_execution_status!r}."
            ),
        )

    if broker_order_id is None:
        return ExecutionResult(
            proposal_id,
            symbol,
            None,
            "NO_BROKER_ORDER_ID",
            "The local paper proposal does not have a broker_order_id.",
        )

    broker_cfg = cfg.get("broker", {})
    host = broker_cfg.get("host", "127.0.0.1")
    port = int(broker_cfg.get("port", 4002))
    base_client_id = int(broker_cfg.get("client_id", 1))
    client_id = base_client_id + 1

    is_paper, _, all_accounts = verify_paper_account(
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
                f"Paper-account verification failed: {all_accounts}. "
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
            if 2100 <= errorCode <= 2199:
                return
            self.error_msg = f"Error {errorCode}: {errorString}"

    app = OpenOrdersReader()
    app.connect(host, port, client_id)

    thread = threading.Thread(target=app.run, daemon=True)
    thread.start()

    try:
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

        # Read-only. Includes active orders submitted by API clients other
        # than this reconciliation client ID.
        app.reqAllOpenOrders()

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
        if local_execution_status == "PAPER_ORDER_STAGED":
            detail = (
                "No matching order was returned by the current IB Gateway "
                "session. An untransmitted transmit=False order can be "
                "session-local or may no longer be held after a Gateway restart."
            )
        else:
            detail = (
                "No matching active order was returned by the current "
                "read-only reconciliation session. A submitted order may "
                "already be filled, cancelled, or unavailable to this "
                "specific reconciliation request."
            )

        return ExecutionResult(
            proposal_id,
            symbol,
            broker_order_id,
            "NOT_FOUND_IN_CURRENT_SESSION",
            detail,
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