"""Find working orders at IBKR that this bot did not place.

GTC orders outlive the program that placed them (an old stop sold UNH weeks
after protection was switched off). The morning health check lists every open
order on the account and flags any the bot's records can't explain. It never
cancels anything: the user decides.

An order is the bot's when:
- its order id is recorded on a proposal for the same stock (entry, stop or
  target), or
- it is for a core / T-bill holding (the allocator's own trades), or
- it is one of the bot's bought calls (marked in the order reference), or
- it is a covered call on the core holding and `covered_calls` is on, or
- protect_external_positions is on and it is a SELL protecting a held stock the
  bot didn't open (the exit monitor adds those).
"""
from .allocator_symbols import portfolio_cfg, portfolio_symbols
from .option_positions import is_option
from .symbols import from_ib

ORDER_ID_FIELDS = ("broker_order_id", "broker_stop_order_id", "broker_target_order_id")


def recorded_order_ids(registry: dict) -> set[tuple[str, int]]:
    ids = set()
    for p in (registry.get("proposals") or {}).values():
        sym = str(p.get("symbol") or "").upper()
        for field in ORDER_ID_FIELDS:
            value = p.get(field)
            if value not in (None, ""):
                try:
                    ids.add((sym, int(value)))
                except (TypeError, ValueError):
                    pass
    return ids


def describe(trade) -> str:
    o = trade.order
    sym = from_ib(trade.contract.symbol)
    qty = trade.orderStatus.remaining or o.totalQuantity
    price = ""
    if o.orderType in ("STP", "STP LMT", "TRAIL") and o.auxPrice:
        price = f" at {o.auxPrice:.2f}"
    elif o.orderType in ("LMT", "STP LMT") and o.lmtPrice and o.lmtPrice < 1e9:
        price = f" limit {o.lmtPrice:.2f}"
    return f"{sym} {o.action} {qty:g} {o.orderType}{price} {o.tif or ''}".strip()


def unexpected_orders(cfg: dict, trades: list, registry: dict, held_symbols: set[str]) -> list[str]:
    known = recorded_order_ids(registry)
    allocator = portfolio_symbols(cfg)
    protect = bool((cfg.get("exits") or {}).get("protect_external_positions", True))
    managed = {str(p.get("symbol") or "").upper() for p in (registry.get("proposals") or {}).values()
               if any(p.get(f) not in (None, "") for f in ORDER_ID_FIELDS)}
    calls_on = bool((cfg.get("covered_calls") or {}).get("enabled"))
    core = portfolio_cfg(cfg)["core_symbol"].upper()
    found = []
    for t in trades:
        if str(getattr(t.order, "orderRef", "") or "").startswith("optcall:"):
            continue
        if calls_on and is_option(t.contract) and t.contract.right[:1] == "C" and from_ib(t.contract.symbol) == core:
            continue
        if getattr(t.contract, "secType", "STK") != "STK":
            found.append(describe(t) + f" ({t.contract.secType})")
            continue
        sym = from_ib(t.contract.symbol)
        if (sym, int(t.order.orderId or 0)) in known or sym in allocator:
            continue
        if protect and t.order.action == "SELL" and sym in held_symbols and sym not in managed:
            continue
        found.append(describe(t))
    return found


def audit_message(found: list[str], total: int) -> str:
    if not found:
        return f"Open orders at IBKR: {total}, all placed by the bot."
    lines = "\n".join(f"- {d}" for d in found)
    return (f"WARNING: {len(found)} open order(s) at IBKR the bot did not place:\n{lines}\n"
            "They will still execute if triggered. Cancel them in IBKR if you don't want them.")
