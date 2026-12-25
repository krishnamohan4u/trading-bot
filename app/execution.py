"""One-tap execution: approve -> risk checks -> bracket order, in a single call."""
import asyncio
import logging
import threading
from dataclasses import dataclass, field

from . import broker
from .market_hours import is_market_open
from .paper_preflight import run_paper_preflight
from .proposal_store import (
    cancel_approved_proposal,
    confirm_paper_order,
    decide_proposal,
    load_registry,
    mark_proposal_as_staged,
    mark_proposal_transmitted,
    save_paper_preflight_result,
    update_proposal_fields,
)
from .trade_plan import compute_target, exits_cfg
from .usd_cash import CashUnavailable, InsufficientUSD

logger = logging.getLogger(__name__)

# One trading action at a time in this process (shared IB client ID).
TRADING_LOCK = threading.Lock()


@dataclass
class ExecResult:
    status: str  # PLACED, BLOCKED, ERROR, NOT_FOUND, EXPIRED, ALREADY_DECIDED
    symbol: str = ""
    detail: str = ""
    failed_checks: list = field(default_factory=list)

    def message(self) -> str:
        if self.status == "PLACED":
            return f"ORDER PLACED: {self.symbol}\n{self.detail}"
        if self.status == "BLOCKED":
            lines = [f"NOT PLACED: {self.symbol} (blocked by risk checks)"]
            lines += [f"- {c}" for c in self.failed_checks] or [self.detail]
            lines.append("No order was sent.")
            return "\n".join(lines)
        return f"{self.status}: {self.symbol}\n{self.detail}"


def _ensure_event_loop() -> None:
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())


def approve_and_execute(proposal_id: str, cfg: dict, user_id, username) -> ExecResult:
    _ensure_event_loop()
    registry = load_registry()
    proposal = registry["proposals"].get(proposal_id)
    if not proposal:
        return ExecResult("NOT_FOUND", detail="Proposal not found.")
    symbol = proposal["symbol"]

    # 1. Record the approval (old proposals already approved can continue).
    if proposal.get("status") == "PENDING":
        result, proposal, reason = decide_proposal(
            proposal_id,
            "APPROVED",
            user_id,
            username,
            approval_limits=cfg.get("approval_limits", {}),
            account_equity=float(cfg.get("approval_gate_account_equity", 0)),
        )
        if result == "BLOCKED_BY_RISK_GATE":
            return ExecResult("BLOCKED", symbol, reason, [reason])
        if result != "RECORDED":
            return ExecResult(result, symbol, reason)
    elif proposal.get("status") != "APPROVED":
        return ExecResult("ALREADY_DECIDED", symbol, f"Proposal is {proposal.get('status')}.")

    if proposal.get("execution_status") == "NOT_SUBMITTED":
        confirm_paper_order(proposal_id, user_id, username)

    with TRADING_LOCK:
        # 2. Every risk limit, with live account data.
        preflight = run_paper_preflight(proposal_id, cfg)
        save_paper_preflight_result(proposal_id, preflight)
        if not preflight.get("passed"):
            failed = [f"{c['name']}: {c['detail']}" for c in preflight["checks"] if not c["passed"]]
            # Release the approval so it doesn't hold risk capacity until it expires.
            cancel_approved_proposal(proposal_id, user_id, username or "auto")
            return ExecResult("BLOCKED", symbol, "Preflight failed.", failed)

        # 3. Bracket order.
        proposal = load_registry()["proposals"][proposal_id]
        entry = float(proposal["entry_price"])
        stop = float(proposal["stop_price"])
        target = proposal.get("target_price") or compute_target(entry, stop, exits_cfg(cfg))

        try:
            with broker.trading_session(cfg) as ib:
                from .allocator import raise_cash

                cash_note = raise_cash(ib, cfg, int(proposal["size"]) * entry)
                # Record before sending, so a crash can never leave an unrecorded order.
                mark_proposal_as_staged(proposal_id, -1)
                placed = broker.place_bracket(ib, symbol, int(proposal["size"]), entry, stop, target)
                placed["cash_note"] = cash_note
        except (InsufficientUSD, CashUnavailable) as exc:
            # Raised before any buy order is sent: release the approval.
            cancel_approved_proposal(proposal_id, user_id, username or "auto")
            return ExecResult("BLOCKED", symbol, str(exc), [str(exc)])
        except Exception as exc:
            logger.exception("Bracket placement failed for %s", symbol)
            update_proposal_fields(proposal_id, execution_status="PAPER_ORDER_ERROR",
                                   last_gateway_detail=str(exc))
            return ExecResult("ERROR", symbol, f"{type(exc).__name__}: {exc}")

    mark_proposal_transmitted(proposal_id, placed["parent_id"], ",".join(
        f"{k}={v}" for k, v in placed["statuses"].items()))
    update_proposal_fields(
        proposal_id,
        managed=True,
        target_price=target,
        broker_stop_order_id=placed["stop_id"],
        broker_target_order_id=placed["take_profit_id"],
        initial_stop_price=stop,
        current_stop_price=stop,
        bracket_errors=placed["errors"],
        execution_status="PAPER_ORDER_SUBMITTED" if placed["ok"] else "PAPER_ORDER_REJECTED",
    )

    if not placed["ok"]:
        return ExecResult("ERROR", symbol, "IBKR rejected the order: " + "; ".join(placed["errors"]))

    note = ""
    if placed.get("queued") or not is_market_open():
        note = "\nMarket is closed: the order will work at the next open."
    if placed.get("cash_note"):
        note += "\n" + placed["cash_note"]
    return ExecResult(
        "PLACED",
        symbol,
        (
            f"BUY {proposal['size']} @ {entry:.2f} limit (DAY)\n"
            f"Stop-loss {stop:.2f} (GTC)"
            + (f" | Take-profit {target:.2f} (GTC)" if target else " | no fixed target: trailing stop + exit rules")
            + f"\nOrder IDs: entry {placed['parent_id']}, stop {placed['stop_id']}"
            + (f", target {placed['take_profit_id']}" if target else "")
            + note
        ),
    )
