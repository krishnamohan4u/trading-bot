import logging
import threading
from datetime import datetime, timezone

from . import safety
from .audit import append_audit_entry
from .config import load_config
from .data import bars_to_dataframe, compute_indicators
from .earnings import earnings_status
from .ib_client import IBClient
from .logsetup import LOGS_DIR, setup_logging
from .notifications import (
    format_proposal_message,
    proposal_buttons,
    send_telegram_message,
)
from .proposal_store import attach_telegram_message, load_registry, parse_datetime, save_proposal
from .proposals import Proposal
from .strategies import get_strategy, market_context
from .universe import live_watchlist
from .trade_plan import (
    compute_stop,
    compute_target,
    exits_cfg,
    market_regime_ok,
    position_size,
)

logger = logging.getLogger(__name__)

# Scheduled and /generate scans share one IBKR client ID: one scan at a time.
SCAN_LOCK = threading.Lock()

INSTRUMENT_NAMES = {
    "AAPL": "Apple Inc.",
    "AMD": "Advanced Micro Devices, Inc.",
    "AMZN": "Amazon.com, Inc.",
    "ARKK": "ARK Innovation ETF",
    "DIS": "The Walt Disney Company",
    "GOOGL": "Alphabet Inc. Class A",
    "META": "Meta Platforms, Inc.",
    "MSFT": "Microsoft Corporation",
    "NVDA": "NVIDIA Corporation",
    "QQQ": "Invesco QQQ Trust",
    "SMH": "VanEck Semiconductor ETF",
    "SPY": "SPDR S&P 500 ETF Trust",
    "TSLA": "Tesla, Inc.",
    "UNH": "UnitedHealth Group",
    "XLK": "Technology Select Sector SPDR Fund",
}


def instrument_name(symbol: str) -> str:
    return INSTRUMENT_NAMES.get(symbol.upper(), symbol.upper())


def _indicators(ib: IBClient, symbol: str) -> dict:
    contract = ib.get_stock_contract(symbol)
    bars = ib.request_historical_bars(contract, duration="1 Y", bar_size="1 day")
    df = bars_to_dataframe(bars)
    return compute_indicators(df) if not df.empty else {}


def live_price_check(ib: IBClient, symbol: str, indicators: dict) -> str | None:
    """Update indicators["current_price"] from a live quote; return a note for the proposal."""
    try:
        quote = ib.get_market_quote(ib.qualify_contract(ib.get_stock_contract(symbol)))
    except Exception as exc:
        logger.warning("Quote for %s failed (%s); using the daily bar.", symbol, exc)
        quote = None
    if not quote:
        return "price from daily bar (no quote)"
    if quote["source"] == "DELAYED":
        return "price DELAYED ~15 min (no real-time data subscription)"
    indicators["current_price"] = float(quote["price"])
    return f"real-time price {float(quote['price']):.2f}"


def proposed_today(registry: dict, now: datetime | None = None) -> set:
    """Symbols already proposed this New York day, whatever was decided."""
    today = (now or datetime.now(timezone.utc)).astimezone(safety.MARKET_TZ).date()
    return {
        str(p.get("symbol", "")).upper()
        for p in registry.get("proposals", {}).values()
        if p.get("created_at_utc")
        and parse_datetime(p["created_at_utc"]).astimezone(safety.MARKET_TZ).date() == today
    }


def scan(cfg: dict, ib: IBClient, account_equity: float,
         skip: set = frozenset()) -> tuple[list[dict], str]:
    """Evaluate the watchlist. Returns (proposals ranked best first, market note)."""
    params = cfg.get("strategy", {}).get("params", {})
    exits = exits_cfg(cfg)
    risk_cfg = cfg.get("risk", {})
    strat = get_strategy(cfg)

    market_note = "market filter off"
    spy = _indicators(ib, "SPY")
    spy_context = market_context(spy)
    if params.get("market_filter", True):
        ok, market_note = market_regime_ok(spy)
        if not ok:
            logger.info("Market filter: %s. No new long entries.", market_note)
            return [], market_note
        logger.info("Market filter passed: %s", market_note)

    proposals = []
    for symbol in live_watchlist(cfg):
        if symbol.upper() in skip:
            continue
        try:
            indicators = _indicators(ib, symbol)
            if not indicators:
                logger.warning("No historical bars for %s", symbol)
                continue
            indicators.update(spy_context)

            # Check the cheap price rules first; only look up earnings for candidates.
            passed, reason = strat.signal(indicators, params, "PASS")
            if not passed:
                logger.info("%s did not pass %s: %s", symbol, strat.name, reason)
                continue

            block_days = int(params.get("earnings_block_days", 7))
            if block_days > 0:
                e_status, e_detail = earnings_status(
                    symbol, block_days, bool(params.get("earnings_unknown_blocks", False)))
            else:  # 0 = rule off: no earnings lookup at all
                e_status, e_detail = "PASS", "earnings rule off"
            passed, reason = strat.signal(indicators, params, e_status)
            if not passed:
                logger.info("%s blocked: %s (%s)", symbol, reason, e_detail)
                continue

            # Price check: a live quote replaces today's bar (which may lag); the
            # breakout must still hold at the live price. Delayed quotes are noted.
            price_note = live_price_check(ib, symbol, indicators)
            passed, reason = strat.signal(indicators, params, e_status)
            if not passed:
                logger.info("%s no longer passes at the live price: %s", symbol, reason)
                continue

            entry = round(float(indicators["current_price"]), 2)
            atr = indicators.get("atr_14")
            stop = compute_stop(entry, atr, exits)
            target = compute_target(entry, stop, exits)
            size = position_size(
                account_equity,
                float(risk_cfg.get("risk_per_trade_pct", 1.0)),
                entry,
                stop,
                float(risk_cfg["max_position_value_pct"]),
            )
            if size <= 0:
                logger.warning("Computed size <= 0 for %s, skipping.", symbol)
                continue

            risk_usd = size * (entry - stop)
            proposal = Proposal(
                symbol=symbol,
                side="BUY",
                entry_price=entry,
                stop_price=stop,
                target_price=target,
                size=size,
                risk_pct=risk_usd / account_equity * 100.0,
                risk_usd=risk_usd,
                rationale=(
                    f"{strat.name}: {reason}; 6m {indicators.get('return_6m_pct', 0):.1f}%, "
                    f"RSI {indicators.get('rsi_14', 0):.1f}, ATR {float(atr or 0):.2f}; {e_detail}; {price_note}"
                ),
                status="PENDING",
            ).to_dict()
            proposal["company_name"] = instrument_name(symbol)
            proposal["price_source"] = "LIVE" if price_note.startswith("real-time") else "DELAYED"
            proposal["strategy"] = strat.name
            proposal["rank_score"] = float(strat.score(indicators))
            proposals.append(proposal)
            logger.info("Candidate %s: %s", symbol, proposal)

        except Exception as exc:
            logger.error("Error processing %s: %s", symbol, exc, exc_info=True)

    # Best score first (strategy-specific): the backtest and auto mode take trades in this order.
    proposals.sort(key=lambda p: p["rank_score"], reverse=True)
    return proposals, market_note


def run_proposals_loop(scheduled: bool = False, quiet: bool = False) -> int:
    """Scan and send proposals. Returns how many were created.

    Symbols already held or on order are never offered.
    scheduled: offer each symbol only once per day.
    quiet: no Telegram message when the market filter blocks the scan.
    """
    with SCAN_LOCK:
        return _run_proposals(scheduled, quiet)


def _run_proposals(scheduled: bool, quiet: bool) -> int:
    cfg = load_config()
    auto = bool(cfg.get("automation", {}).get("auto_execute", False))
    bot_token = cfg["telegram"]["bot_token"]
    chat_id = cfg["telegram"]["chat_id"]

    def notify(text: str, markup: dict | None = None):
        if bot_token and chat_id:
            return send_telegram_message(bot_token, chat_id, text, reply_markup=markup)
        return None

    if cfg["execution_mode"] == "STOP" or safety.stop_file_present():
        logger.info("Trading is stopped (execution_mode STOP or STOP file). No scan.")
        return 0

    ib = IBClient(
        host=cfg["broker"]["host"],
        port=cfg["broker"]["port"],
        client_id=cfg["broker"]["client_id"],
    )

    try:
        ib.connect()
        account_equity = ib.get_account_value("NetLiquidation")
        logger.info("Account NetLiquidation (USD): %.2f", account_equity)
        if account_equity <= 0:
            logger.error("Account value unavailable; no proposals created.")
            return 0
        taken = ib.occupied_symbols()
        if taken:
            logger.info("Not scanned, already held or on order: %s", ", ".join(sorted(taken)))
        skip = taken | (proposed_today(load_registry()) if scheduled else set())
        proposals, market_note = scan(cfg, ib, account_equity, skip)
    finally:
        ib.disconnect()

    if not proposals:
        logger.info("No proposals. %s", market_note)
        if "below" in market_note and not quiet:
            notify(f"No new trades today: {market_note}.\nThe bot only buys while the market is in an uptrend.")
        return 0

    expiry_minutes = int(cfg.get("proposal_expiry_minutes", 30))
    for proposal in proposals:
        stored = save_proposal(proposal=proposal, expiry_minutes=expiry_minutes)

        if auto:
            from .execution import approve_and_execute

            result = approve_and_execute(stored["id"], cfg, None, "auto")
            notify(format_proposal_message(stored, auto=True) + "\n\n" + result.message())
            append_audit_entry(LOGS_DIR, {"event": "auto_execute", "proposal": stored,
                                          "result": result.status, "detail": result.detail})
            continue

        sent = notify(
            format_proposal_message(stored),
            proposal_buttons(stored["id"], stored["symbol"]),
        )
        if sent:
            attach_telegram_message(stored["id"], chat_id, sent["result"]["message_id"])
        append_audit_entry(LOGS_DIR, {"event": "proposal_sent", "proposal": stored,
                                      "telegram_message_sent": bool(sent)})

    logger.info("Processed %d proposals (auto_execute=%s).", len(proposals), auto)
    return len(proposals)


if __name__ == "__main__":
    setup_logging("proposals_runner")
    run_proposals_loop()
