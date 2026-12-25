"""US dollars the bot may really spend.

IBKR's TotalCashValue adds every currency together, so Canadian dollars look
like spendable USD and a purchase would silently borrow. Buying decisions use
the USD line of the cash ledger instead, minus what open BUY orders will cost.
"""
import asyncio
import math
from dataclasses import dataclass

from .option_positions import is_option, multiplier
from .symbols import from_ib

CASH_TAGS = {"CashBalance", "$LEDGER-CashBalance"}
DONE = {"Cancelled", "ApiCancelled", "Filled", "Inactive"}
SAFETY_FACTOR = 1.01  # commissions and small price moves
LEDGER_TIMEOUT = 15


class CashUnavailable(RuntimeError):
    """IBKR did not report cash by currency: never buy on a guess."""


class InsufficientUSD(RuntimeError):
    """The purchase would need borrowed dollars."""


def usd_from_rows(rows) -> float:
    """USD cash from IBKR account rows. Other currencies but no USD line means 0 USD."""
    cash = [r for r in rows if r.tag in CASH_TAGS]
    # The ledger rows are the ones just requested; plain ones may be minutes old.
    cash = [r for r in cash if r.tag.startswith("$LEDGER")] or cash
    if not cash:
        raise CashUnavailable("IBKR did not report cash by currency; nothing was bought.")
    usd = [r for r in cash if r.currency == "USD"]
    if not usd:
        return 0.0
    try:
        value = float(usd[-1].value)
    except (TypeError, ValueError):
        value = math.nan
    if not math.isfinite(value):
        raise CashUnavailable("IBKR reported an unreadable USD balance; nothing was bought.")
    return value


def usd_balance(ib) -> float:
    """Settled plus unsettled USD cash. Negative when dollars are borrowed."""
    account = ib.managedAccounts()[0]
    req_id = ib.client.getReqId()
    done = ib.wrapper.startReq(req_id)
    ib.client.reqAccountUpdatesMulti(req_id, account, "", True)
    try:
        ib._run(asyncio.wait_for(done, LEDGER_TIMEOUT))
    except asyncio.TimeoutError as exc:
        raise CashUnavailable("IBKR did not answer the cash request; nothing was bought.") from exc
    finally:
        ib.client.cancelAccountUpdatesMulti(req_id)
    return usd_from_rows(ib.accountValues(account))


def _remaining(trade) -> float:
    return max(0.0, float(trade.order.totalQuantity) - float(trade.orderStatus.filled or 0))


def open_buys_usd(trades, price_of, exclude: str | None = None) -> float:
    """Cost of BUY orders still working. `price_of(symbol)` prices market orders."""
    total = 0.0
    for t in trades:
        sym = from_ib(t.contract.symbol)
        if t.order.action != "BUY" or t.orderStatus.status in DONE or sym == (exclude or "").upper():
            continue
        limit = float(t.order.lmtPrice or 0)
        price = limit if 0 < limit < 1e9 else price_of(sym)  # IBKR marks "no limit" with a huge number
        total += _remaining(t) * price * multiplier(t.contract)
    return total


def pending_sells(trades, symbol: str) -> int:
    """Shares of `symbol` already being sold at market."""
    return int(sum(
        _remaining(t) for t in trades
        if from_ib(t.contract.symbol) == symbol.upper() and not is_option(t.contract)
        and t.order.action == "SELL" and t.order.orderType == "MKT"
        and t.orderStatus.status not in DONE
    ))


@dataclass
class Funding:
    ok: bool
    sell_qty: int = 0  # T-bill shares to sell first
    reason: str = ""


def plan_funding(needed: float, available: float, tbill_shares: int = 0, tbill_price: float = 0.0) -> Funding:
    """Can `needed` USD be paid without borrowing, selling T-bills if necessary?"""
    target = needed * SAFETY_FACTOR
    if available >= target:
        return Funding(True)
    if tbill_shares > 0 and tbill_price > 0:
        qty = math.ceil((target - available) * SAFETY_FACTOR / tbill_price)
        if qty <= tbill_shares:
            return Funding(True, sell_qty=qty)
    tbills = tbill_shares * tbill_price
    text = f"Not enough US dollars: needs about {target:,.0f} USD, only {available:,.0f} USD available"
    if tbills > 0:
        text += f" plus {tbills:,.0f} USD in T-bills"
    return Funding(False, reason=text + ". Buying would borrow dollars; convert CAD to USD first.")
