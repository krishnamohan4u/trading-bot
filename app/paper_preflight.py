from datetime import datetime, timezone
from typing import Any

from . import safety
from .allocator_symbols import portfolio_symbols
from .ib_client import IBClient
from .proposal_store import (
    FILLED_STATUSES,
    active_approved_proposals,
    load_registry,
    parse_datetime,
)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def is_expired(proposal: dict) -> bool:
    expires_at = proposal.get("expires_at_utc")

    if not expires_at:
        return True

    return parse_datetime(expires_at) <= now_utc()


def preflight_result(
    passed: bool,
    checks: list[dict[str, Any]],
    proposal: dict | None = None,
) -> dict[str, Any]:
    return {
        "passed": passed,
        "checked_at_utc": now_utc().isoformat(),
        "proposal_id": proposal.get("id") if proposal else None,
        "symbol": proposal.get("symbol") if proposal else None,
        "checks": checks,
    }


def add_check(
    checks: list[dict[str, Any]],
    name: str,
    passed: bool,
    detail: str,
) -> None:
    checks.append(
        {
            "name": name,
            "passed": passed,
            "detail": detail,
        }
    )


def run_paper_preflight(
    proposal_id: str,
    cfg: dict,
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    if cfg.get("execution_mode") != "PAPER_APPROVAL_REQUIRED":
        add_check(
            checks,
            "execution_mode",
            False,
            "execution_mode must equal PAPER_APPROVAL_REQUIRED.",
        )
        return preflight_result(False, checks)

    if cfg.get("kill_switch", True):
        add_check(
            checks,
            "kill_switch",
            False,
            "Kill switch is enabled.",
        )
        return preflight_result(False, checks)

    if safety.stop_file_present():
        add_check(checks, "stop_file", False, "STOP file is present.")
        return preflight_result(False, checks)

    registry = load_registry()
    proposal = registry["proposals"].get(proposal_id)

    if proposal is None:
        add_check(
            checks,
            "proposal_exists",
            False,
            "Proposal was not found in the local registry.",
        )
        return preflight_result(False, checks)

    add_check(checks, "proposal_exists", True, "Proposal found.")

    if proposal.get("status") != "APPROVED":
        add_check(
            checks,
            "proposal_approved",
            False,
            f"Proposal status is {proposal.get('status')}.",
        )
        return preflight_result(False, checks, proposal)

    add_check(checks, "proposal_approved", True, "Proposal is approved.")

    if proposal.get("execution_status") != "PAPER_CONFIRMATION_RECORDED":
        add_check(
            checks,
            "paper_confirmation",
            False,
            "Second paper confirmation has not been recorded.",
        )
        return preflight_result(False, checks, proposal)

    add_check(
        checks,
        "paper_confirmation",
        True,
        "Second paper confirmation is recorded.",
    )

    if is_expired(proposal):
        add_check(
            checks,
            "proposal_expiry",
            False,
            "Proposal has expired.",
        )
        return preflight_result(False, checks, proposal)

    add_check(checks, "proposal_expiry", True, "Proposal is unexpired.")

    limits = cfg.get("approval_limits", {})
    preflight_cfg = cfg.get("paper_preflight", {})
    max_risk_pct = float(limits.get("max_total_approved_risk_pct", 4.5))
    max_live_deviation_pct = float(
        preflight_cfg.get("max_live_entry_deviation_pct", 0.5)
    )
    max_delayed_deviation_pct = float(
        preflight_cfg.get("max_delayed_entry_deviation_pct", 0.25)
    )
    allow_delayed = bool(
        preflight_cfg.get("allow_delayed_market_data", True)
    )

    ib = IBClient(
        host=cfg["broker"]["host"],
        port=cfg["broker"]["port"],
        client_id=int(cfg["broker"]["client_id"]) + 10,
    )

    try:
        ib.connect()

        equity = ib.get_account_value("NetLiquidation")

        if equity <= 0:
            add_check(
                checks,
                "account_equity",
                False,
                "NetLiquidation was not available or was non-positive.",
            )
            return preflight_result(False, checks, proposal)

        add_check(
            checks,
            "account_equity",
            True,
            f"NetLiquidation: {equity:,.2f} USD.",
        )

        active = active_approved_proposals(registry)
        total_risk_usd = sum(
            float(item.get("risk_usd", 0.0))
            for item in active
        )
        total_risk_pct = (total_risk_usd / equity) * 100.0

        if total_risk_pct > max_risk_pct:
            add_check(
                checks,
                "portfolio_risk",
                False,
                f"Active planned risk is {total_risk_pct:.2f}% "
                f"(limit {max_risk_pct:.2f}%).",
            )
            return preflight_result(False, checks, proposal)

        add_check(
            checks,
            "portfolio_risk",
            True,
            f"Active planned risk is {total_risk_pct:.2f}% "
            f"(limit {max_risk_pct:.2f}%).",
        )

        risk_cfg = cfg.get("risk", {})

        def gate(name: str, passed: bool, detail: str) -> bool:
            add_check(checks, name, passed, detail)
            return passed

        # Missing limits or missing account data raise or fail: never skip a gate.
        daily_pnl = ib.get_daily_pnl()
        if daily_pnl is None:
            gate("daily_loss", False, "Daily P&L is unavailable.")
            return preflight_result(False, checks, proposal)

        loss_pct = safety.daily_loss_pct(equity, daily_pnl)
        max_loss_pct = float(risk_cfg["daily_loss_breaker_pct"])
        if not gate(
            "daily_loss",
            loss_pct < max_loss_pct,
            f"Today's loss {loss_pct:.2f}% (breaker {max_loss_pct:.2f}%).",
        ):
            return preflight_result(False, checks, proposal)

        trades_today = safety.staged_today(registry, now_utc())
        max_trades = int(risk_cfg["max_new_trades_per_day"])
        if not gate(
            "daily_trade_count",
            trades_today < max_trades,
            f"Orders staged today: {trades_today} (limit {max_trades}).",
        ):
            return preflight_result(False, checks, proposal)

        allocator_syms = portfolio_symbols(cfg)
        from .option_trades import active_symbols

        # Bought calls have their own limit (options.max_positions).
        occupied = safety.occupied_symbols(
            registry, ib.occupied_symbols(exclude=allocator_syms | active_symbols()))
        max_positions = int(risk_cfg["max_open_positions"])
        if not gate(
            "open_positions",
            len(occupied) < max_positions,
            f"Positions and pending orders: {len(occupied)} (limit {max_positions}).",
        ):
            return preflight_result(False, checks, proposal)

        value = safety.position_value(proposal)
        max_position_pct = float(risk_cfg["max_position_value_pct"])
        position_pct = value / equity * 100.0
        if not gate(
            "position_value",
            position_pct <= max_position_pct,
            f"Position is {position_pct:.1f}% of equity (limit {max_position_pct:.1f}%).",
        ):
            return preflight_result(False, checks, proposal)

        # Core and T-bill holdings are not strategy exposure (same as the backtest).
        gross = ib.get_account_value("GrossPositionValue") - ib.holdings_value(allocator_syms)
        # Filled orders are already inside GrossPositionValue; don't count twice.
        planned = sum(
            safety.position_value(item)
            for item in active
            if item.get("execution_status") not in FILLED_STATUSES
        )
        exposure_pct = (gross + planned) / equity * 100.0
        max_exposure_pct = float(risk_cfg["max_total_exposure_pct"])
        if not gate(
            "total_exposure",
            exposure_pct <= max_exposure_pct,
            f"Held plus approved value is {exposure_pct:.1f}% of equity "
            f"(limit {max_exposure_pct:.1f}%).",
        ):
            return preflight_result(False, checks, proposal)

        symbol = proposal["symbol"]

        if ib.has_open_position(symbol):
            add_check(
                checks,
                "same_symbol_position",
                False,
                f"An open position already exists for {symbol}.",
            )
            return preflight_result(False, checks, proposal)

        add_check(
            checks,
            "same_symbol_position",
            True,
            f"No open position exists for {symbol}.",
        )

        if ib.has_open_order(symbol):
            add_check(
                checks,
                "same_symbol_order",
                False,
                f"An open order already exists for {symbol}.",
            )
            return preflight_result(False, checks, proposal)

        add_check(
            checks,
            "same_symbol_order",
            True,
            f"No open order exists for {symbol}.",
        )

        contract = ib.qualify_contract(ib.get_stock_contract(symbol))
        quote = ib.get_market_quote(
            contract,
            allow_delayed=allow_delayed,
        )

        if quote is None:
            add_check(
                checks,
                "market_price",
                False,
                "No valid live or delayed market price was available.",
            )
            return preflight_result(False, checks, proposal)

        current_price = float(quote["price"])
        quote_source = quote["source"]
        entry_price = float(proposal["entry_price"])
        deviation_pct = abs(current_price - entry_price) / entry_price * 100.0

        max_deviation_pct = (
            max_delayed_deviation_pct
            if quote_source == "DELAYED"
            else max_live_deviation_pct
        )

        add_check(
            checks,
            "market_price",
            True,
            f"{quote_source} price: {current_price:,.2f} USD.",
        )

        if deviation_pct > max_deviation_pct:
            add_check(
                checks,
                "entry_deviation",
                False,
                f"{quote_source} price {current_price:,.2f}; reviewed entry "
                f"{entry_price:,.2f}; deviation {deviation_pct:.2f}% "
                f"exceeds {max_deviation_pct:.2f}%.",
            )
            return preflight_result(False, checks, proposal)

        add_check(
            checks,
            "entry_deviation",
            True,
            f"{quote_source} price {current_price:,.2f}; reviewed entry "
            f"{entry_price:,.2f}; deviation {deviation_pct:.2f}% "
            f"within {max_deviation_pct:.2f}%.",
        )

        return preflight_result(True, checks, proposal)

    except Exception as exc:
        add_check(
            checks,
            "broker_read_only_connection",
            False,
            f"{type(exc).__name__}: {exc}",
        )
        return preflight_result(False, checks, proposal)

    finally:
        ib.disconnect()
