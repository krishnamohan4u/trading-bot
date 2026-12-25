"""Telling option contracts apart from shares. IBKR gives both the same symbol ("VOO")."""
from datetime import datetime

from .symbols import from_ib

DONE = {"Cancelled", "ApiCancelled", "Filled", "Inactive"}


def is_option(contract) -> bool:
    return getattr(contract, "secType", "STK") == "OPT"


def multiplier(contract) -> int:
    return int(getattr(contract, "multiplier", None) or 100) if is_option(contract) else 1


def expiry_date(contract):
    return datetime.strptime(contract.lastTradeDateOrContractMonth[:8], "%Y%m%d").date()


def label(contract) -> str:
    """'VOO', or 'VOO 29Jan27 710C' for an option."""
    sym = from_ib(contract.symbol)
    if not is_option(contract):
        return sym
    return f"{sym} {expiry_date(contract):%d%b%y} {contract.strike:g}{contract.right[:1]}"


def _is_call_on(contract, symbol: str) -> bool:
    return is_option(contract) and contract.right[:1] == "C" and from_ib(contract.symbol) == symbol.upper()


def short_calls(ib, symbol: str) -> list:
    """Open positions in sold calls on `symbol`."""
    return [p for p in ib.positions() if _is_call_on(p.contract, symbol) and p.position < 0]


def working_call_orders(ib, symbol: str, action: str) -> list:
    return [t for t in ib.openTrades() if _is_call_on(t.contract, symbol) and t.order.action == action
            and t.orderStatus.status not in DONE]


def locked_shares(ib, symbol: str) -> int:
    """Shares that must be kept because a sold call (or an order to sell one) relies on them."""
    sold = sum(-p.position * multiplier(p.contract) for p in short_calls(ib, symbol))
    selling = sum((t.order.totalQuantity - (t.orderStatus.filled or 0)) * multiplier(t.contract)
                  for t in working_call_orders(ib, symbol, "SELL"))
    return int(sold + selling)
