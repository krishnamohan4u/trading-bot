import logging
from pathlib import Path

from . import safety
from .audit import append_audit_entry
from .config import load_config
from .data import bars_to_dataframe, compute_indicators
from .ib_client import IBClient
from .notifications import (
    format_proposal_message,
    proposal_buttons,
    send_telegram_message,
)
from .proposal_store import attach_telegram_message, save_proposal
from .proposals import Proposal
from .strategy import evaluate_trend_volume_swing_long

logs_dir = Path(__file__).resolve().parent.parent / "logs"
logs_dir.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(logs_dir / "proposals_runner.log"),
    ],
)
logger = logging.getLogger(__name__)

INSTRUMENT_NAMES = {
    "AAPL": "Apple Inc.",
    "AMD": "Advanced Micro Devices, Inc.",
    "AMZN": "Amazon.com, Inc.",
    "ARKK": "ARK Innovation ETF",
    "GOOGL": "Alphabet Inc. Class A",
    "META": "Meta Platforms, Inc.",
    "MSFT": "Microsoft Corporation",
    "NVDA": "NVIDIA Corporation",
    "QQQ": "Invesco QQQ Trust",
    "SMH": "VanEck Semiconductor ETF",
    "SPY": "SPDR S&P 500 ETF Trust",
    "TSLA": "Tesla, Inc.",
    "XLK": "Technology Select Sector SPDR Fund",
}


def instrument_name(symbol: str) -> str:
    return INSTRUMENT_NAMES.get(symbol.upper(), symbol.upper())


def compute_stop_price(current_price: float, sma_50: float) -> float:
    stop_by_pct = current_price * 0.975

    if sma_50 and sma_50 < current_price:
        return min(stop_by_pct, sma_50 * 0.99)

    return stop_by_pct


def compute_position_size(
    account_equity: float,
    risk_pct: float,
    entry: float,
    stop: float,
) -> int:
    if entry <= 0 or stop >= entry:
        return 0

    risk_per_share = entry - stop
    risk_dollars = account_equity * (risk_pct / 100.0)
    return max(0, int(risk_dollars / risk_per_share))


def run_proposals_loop() -> int:
    cfg = load_config()

    logger.info("Execution mode: %s", cfg["execution_mode"])
    logger.info("Watchlist: %s", cfg.get("watchlist", []))

    if cfg["execution_mode"] == "STOP" or safety.stop_file_present():
        logger.info(
            "Execution mode is STOP. No proposals or orders will be generated."
        )
        return 0

    ib = IBClient(
        host=cfg["broker"]["host"],
        port=cfg["broker"]["port"],
        client_id=cfg["broker"]["client_id"],
    )

    try:
        ib.connect()
        logger.info("IB Gateway connected successfully")

        account_equity = ib.get_account_value("NetLiquidation")
        logger.info("Account NetLiquidation (USD): %.2f", account_equity)
        if account_equity <= 0:
            logger.error("Account value unavailable; no proposals created.")
            return 0

        watchlist = cfg.get("watchlist", [])
        strategy_params = cfg.get("strategy", {}).get("params", {})
        risk_pct = cfg.get("risk", {}).get("risk_per_trade_pct", 1.5)
        expiry_minutes = cfg.get("proposal_expiry_minutes", 30)

        proposals = []

        for symbol in watchlist:
            try:
                contract = ib.get_stock_contract(symbol)
                bars = ib.request_historical_bars(
                    contract,
                    duration="1 Y",
                    bar_size="1 day",
                )
                df = bars_to_dataframe(bars)

                if df.empty:
                    logger.warning("No historical bars for %s", symbol)
                    continue

                indicators = compute_indicators(df)
                result = evaluate_trend_volume_swing_long(
                    indicators=indicators,
                    earnings_status="PASS",
                    params=strategy_params,
                )

                if result["decision"] != "PASS":
                    logger.info(
                        "%s did not pass strategy rules: %s",
                        symbol,
                        result.get("reason", "No reason returned"),
                    )
                    continue

                current_price = float(indicators["current_price"])
                sma_50 = indicators.get("sma_50")
                sma_50 = float(sma_50) if sma_50 is not None else None

                stop_price = compute_stop_price(current_price, sma_50)
                size = compute_position_size(
                    account_equity,
                    risk_pct,
                    current_price,
                    stop_price,
                )
                size = safety.cap_size(
                    size,
                    account_equity,
                    current_price,
                    float(cfg["risk"]["max_position_value_pct"]),
                )

                if size <= 0:
                    logger.warning("Computed size <= 0 for %s, skipping.", symbol)
                    continue

                rationale = (
                    "Trend+volume swing v1; "
                    "1m return %.1f%%; RSI %.1f"
                ) % (
                    indicators["return_1m_pct"],
                    indicators["rsi_14"],
                )

                proposal = Proposal(
                    symbol=symbol,
                    side="BUY",
                    entry_price=current_price,
                    stop_price=float(stop_price),
                    size=size,
                    risk_pct=(
                        size * (current_price - float(stop_price))
                        / account_equity * 100.0
                    ),
                    risk_usd=size * (current_price - float(stop_price)),
                    rationale=rationale,
                    status="PENDING",
                )

                proposal_dict = proposal.to_dict()
                proposal_dict["company_name"] = instrument_name(symbol)
                proposals.append(proposal_dict)

                logger.info(
                    "Created proposal for %s (%s): %s",
                    symbol,
                    proposal_dict["company_name"],
                    proposal_dict,
                )

            except Exception as exc:
                logger.error(
                    "Error processing %s: %s",
                    symbol,
                    exc,
                    exc_info=True,
                )

        if not proposals:
            logger.info("No PASS proposals to send.")
            return 0

        bot_token = cfg["telegram"]["bot_token"]
        chat_id = cfg["telegram"]["chat_id"]

        if not bot_token or not chat_id:
            logger.warning("Telegram credentials missing - skipping notifications.")
            return 0

        for proposal_dict in proposals:
            stored_proposal = save_proposal(
                proposal=proposal_dict,
                expiry_minutes=int(expiry_minutes),
            )

            telegram_result = send_telegram_message(
                bot_token=bot_token,
                chat_id=chat_id,
                text=format_proposal_message(stored_proposal),
                reply_markup=proposal_buttons(
                    proposal_id=stored_proposal["id"],
                    symbol=stored_proposal["symbol"],
                ),
            )

            sent = telegram_result is not None

            if sent:
                message_id = telegram_result["result"]["message_id"]

                attach_telegram_message(
                    proposal_id=stored_proposal["id"],
                    chat_id=chat_id,
                    message_id=message_id,
                )

                logger.info(
                    "Sent Telegram proposal with buttons for %s (%s).",
                    stored_proposal["symbol"],
                    stored_proposal["company_name"],
                )
            else:
                logger.error(
                    "Failed to send Telegram proposal for %s.",
                    stored_proposal["symbol"],
                )

            append_audit_entry(
                logs_dir,
                {
                    "event": "proposal_sent",
                    "proposal": stored_proposal,
                    "telegram_message_sent": sent,
                },
            )

        logger.info(
            "Sent %d proposals to Telegram with approval buttons.",
            len(proposals),
        )
        return len(proposals)

    except Exception:
        logger.exception("Error during proposals run")
        raise
    finally:
        ib.disconnect()
        logger.info("IB Gateway disconnected")


if __name__ == "__main__":
    run_proposals_loop()
