import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

from .config import load_config
from .notifications import (
    answer_callback_query,
    edit_message_reply_markup,
    send_telegram_message,
)

from .paper_executor import submit_staged_order
from .paper_preflight import run_paper_preflight
from .proposal_store import (
    cancel_approved_proposal,
    confirm_paper_order,
    decide_proposal,
    save_paper_preflight_result,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DECISIONS_FILE = DATA_DIR / "proposal_decisions.jsonl"
POLL_TIMEOUT_SECONDS = 30


def append_decision(record: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    with DECISIONS_FILE.open("a", encoding="utf-8") as file:
        file.write(json.dumps(record) + "\n")


def handle_stage_command(
    bot_token: str,
    expected_chat_id: str,
    cfg: dict,
    message: dict,
) -> None:
    """
    Handle /stage <proposal_id> command.
    Usage: /stage 40ab364c-2e21-44fb-b0cd-503ee2c85a42
    """
    chat_id = str(message.get("chat", {}).get("id", ""))
    user = message.get("from", {})
    text = message.get("text", "").strip()

    if chat_id != str(expected_chat_id):
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text="Unauthorized chat.",
        )
        return

    parts = text.split()
    if len(parts) != 2:
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text="Usage: /stage <proposal_id>",
        )
        return

    _, proposal_id = parts

    result = submit_staged_order(proposal_id, cfg)

    # Treat already-staged as informational, not an error
    if result.status == "ALREADY_STAGED":
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=(
                f"Proposal {proposal_id} ({result.symbol}) is already staged.\n"
                f"Broker order ID: {result.order_id}\n"
                f"Broker order status: {getattr(result, 'broker_order_status', 'N/A')}\n"
                "No new order was created."
            ),
        )
        return

    if result.status in ("NOT_FOUND", "NOT_READY", "BLOCKED", "ERROR"):
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=(
                f"Stage failed for {result.symbol or proposal_id}:\n"
                f"Status: {result.status}\n"
                f"Detail: {result.detail}"
            ),
        )
        return

    # Success: STAGED or STAGED_NO_STATUS
    send_telegram_message(
        bot_token=bot_token,
        chat_id=chat_id,
        text=(
            f"Staged order created for {result.symbol}:\n"
            f"Proposal ID: {result.proposal_id}\n"
            f"Broker order ID: {result.order_id}\n"
            f"Status: {result.status}\n"
            f"Detail: {result.detail}\n"
            "This order is staged (transmit=False) and has NOT been sent to the market."
        ),
    )


def telegram_get_updates(bot_token: str, offset: int | None) -> list[dict]:
    url = f"https://api.telegram.org/bot{bot_token}/getUpdates"

    params = {
        "timeout": POLL_TIMEOUT_SECONDS,
        "allowed_updates": json.dumps(["callback_query", "message"]),
    }

    if offset is not None:
        params["offset"] = offset

    response = requests.get(
        url,
        params=params,
        timeout=POLL_TIMEOUT_SECONDS + 10,
    )
    response.raise_for_status()

    payload = response.json()

    if not payload.get("ok"):
        raise RuntimeError(f"Telegram getUpdates failed: {payload}")

    return payload.get("result", [])


def remove_buttons(
    bot_token: str,
    chat_id: str,
    message_id: int | None,
) -> None:
    if message_id is None:
        return

    edit_message_reply_markup(
        bot_token=bot_token,
        chat_id=chat_id,
        message_id=message_id,
        reply_markup={"inline_keyboard": []},
    )


def review_buttons(proposal_id: str, symbol: str) -> dict:
    return {
        "inline_keyboard": [
            [
                {
                    "text": f"CONFIRM PAPER {symbol}",
                    "callback_data": f"F:{proposal_id}",
                },
            ],
            [
                {
                    "text": f"CANCEL APPROVAL {symbol}",
                    "callback_data": f"C:{proposal_id}",
                },
            ],
        ]
    }


def format_paper_review(proposal: dict) -> str:
    entry = float(proposal["entry_price"])
    stop = float(proposal["stop_price"])
    size = int(proposal["size"])
    risk_usd = float(proposal["risk_usd"])
    gross_exposure = entry * size
    name = proposal.get("company_name", proposal["symbol"])

    return "\n".join(
        [
            f"PAPER ORDER REVIEW: {proposal['symbol']}",
            name,
            "",
            f"Action: BUY {size} shares",
            f"Limit price: {entry:,.2f}",
            f"Protective stop: {stop:,.2f}",
            f"Estimated position value: {gross_exposure:,.2f} USD",
            f"Maximum planned risk: {risk_usd:,.2f} USD",
            f"Proposal expires: {proposal.get('expires_at_utc', 'Unknown')}",
            "",
            "This is a second review only.",
            "Confirming records paper intent but does not submit an order.",
        ]
    )


def handle_cancel(
    bot_token: str,
    chat_id: str,
    message_id: int | None,
    callback_id: str,
    proposal_id: str,
    user: dict,
) -> None:
    result, proposal, reason = cancel_approved_proposal(
        proposal_id=proposal_id,
        telegram_user_id=user.get("id"),
        telegram_username=user.get("username"),
    )

    if result == "NOT_FOUND":
        answer_callback_query(bot_token, callback_id, "Proposal not found.", True)
        remove_buttons(bot_token, chat_id, message_id)
        return

    if result == "ALREADY_CANCELED":
        answer_callback_query(
            bot_token,
            callback_id,
            "Approval was already canceled.",
            True,
        )
        remove_buttons(bot_token, chat_id, message_id)
        return

    if result == "NOT_APPROVED":
        answer_callback_query(
            bot_token,
            callback_id,
            "This proposal is not currently approved.",
            True,
        )
        remove_buttons(bot_token, chat_id, message_id)
        return

    symbol = proposal["symbol"]

    append_decision(
        {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "proposal_id": proposal_id,
            "symbol": symbol,
            "decision": "CANCELED",
            "telegram_user_id": user.get("id"),
            "telegram_username": user.get("username"),
            "chat_id": chat_id,
            "telegram_message_id": message_id,
            "execution_status": "NOT_SUBMITTED",
            "reason": reason,
        }
    )

    answer_callback_query(bot_token, callback_id, f"CANCELED: {symbol}")
    remove_buttons(bot_token, chat_id, message_id)

    send_telegram_message(
        bot_token=bot_token,
        chat_id=chat_id,
        text=(
            f"CANCELED: {symbol}\n"
            f"Proposal ID: {proposal_id}\n"
            "Approval canceled. Risk capacity released.\n"
            "No broker order was submitted."
        ),
    )

    logger.info("CANCELED approval for %s (%s)", symbol, proposal_id)


def handle_paper_confirmation(
    bot_token: str,
    chat_id: str,
    message_id: int | None,
    callback_id: str,
    proposal_id: str,
    user: dict,
    cfg: dict,
) -> None:
    result, proposal, reason = confirm_paper_order(
        proposal_id=proposal_id,
        telegram_user_id=user.get("id"),
        telegram_username=user.get("username"),
    )

    if result == "NOT_FOUND":
        answer_callback_query(bot_token, callback_id, "Proposal not found.", True)
        remove_buttons(bot_token, chat_id, message_id)
        return

    if result == "NOT_APPROVED":
        answer_callback_query(
            bot_token,
            callback_id,
            "Only an approved proposal can be confirmed.",
            True,
        )
        remove_buttons(bot_token, chat_id, message_id)
        return

    if result == "ALREADY_CONFIRMED":
        answer_callback_query(
            bot_token,
            callback_id,
            "Paper confirmation already recorded.",
            True,
        )
        remove_buttons(bot_token, chat_id, message_id)
        return

    symbol = proposal["symbol"]

    answer_callback_query(
        bot_token,
        callback_id,
        f"PAPER CONFIRMED: checking {symbol}",
    )
    remove_buttons(bot_token, chat_id, message_id)

    preflight = run_paper_preflight(proposal_id, cfg)
    save_result, _ = save_paper_preflight_result(proposal_id, preflight)

    checks_text = "\n".join(
        [
            f"{'PASS' if check['passed'] else 'BLOCKED'}: "
            f"{check['name']} - {check['detail']}"
            for check in preflight.get("checks", [])
        ]
    )

    overall = "PREFLIGHT PASSED" if preflight.get("passed") else "PREFLIGHT BLOCKED"

    append_decision(
        {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "proposal_id": proposal_id,
            "symbol": symbol,
            "decision": "PAPER_CONFIRMED",
            "telegram_user_id": user.get("id"),
            "telegram_username": user.get("username"),
            "chat_id": chat_id,
            "telegram_message_id": message_id,
            "execution_status": "PAPER_CONFIRMATION_RECORDED",
            "reason": reason,
            "paper_preflight_status": (
                "PASSED" if preflight.get("passed") else "BLOCKED"
            ),
            "paper_preflight_saved": save_result == "SAVED",
        }
    )

    send_telegram_message(
        bot_token=bot_token,
        chat_id=chat_id,
        text=(
            f"{overall}: {symbol}\n\n"
            f"{checks_text}\n\n"
            "No broker order was submitted."
        ),
    )

    logger.info(
        "Paper confirmation recorded for %s (%s); preflight=%s",
        symbol,
        proposal_id,
        "PASSED" if preflight.get("passed") else "BLOCKED",
    )


def handle_callback(
    bot_token: str,
    expected_chat_id: str,
    approval_limits: dict,
    account_equity: float,
    cfg: dict,
    callback: dict,
) -> None:
    callback_id = callback["id"]
    callback_data = callback.get("data", "")
    message = callback.get("message", {})
    chat_id = str(message.get("chat", {}).get("id", ""))
    message_id = message.get("message_id")
    user = callback.get("from", {})

    if chat_id != str(expected_chat_id):
        logger.warning("Ignoring callback from unauthorized chat: %s", chat_id)
        answer_callback_query(
            bot_token,
            callback_id,
            "Unauthorized chat.",
            True,
        )
        return

    if ":" not in callback_data:
        answer_callback_query(
            bot_token,
            callback_id,
            "Invalid proposal action.",
            True,
        )
        return

    action_code, proposal_id = callback_data.split(":", 1)

    if action_code not in {"A", "R", "C", "F"} or not proposal_id:
        answer_callback_query(
            bot_token,
            callback_id,
            "Invalid proposal action.",
            True,
        )
        return

    if action_code == "C":
        handle_cancel(
            bot_token,
            chat_id,
            message_id,
            callback_id,
            proposal_id,
            user,
            cfg,
        )
        return

    if action_code == "F":
        handle_paper_confirmation(
            bot_token,
            chat_id,
            message_id,
            callback_id,
            proposal_id,
            user,
            cfg,
        )
        return

    decision = "APPROVED" if action_code == "A" else "REJECTED"

    result, proposal, reason = decide_proposal(
        proposal_id=proposal_id,
        decision=decision,
        telegram_user_id=user.get("id"),
        telegram_username=user.get("username"),
        approval_limits=approval_limits,
        account_equity=account_equity,
    )

    if result == "NOT_FOUND":
        answer_callback_query(
            bot_token,
            callback_id,
            "Proposal not found. It cannot be changed.",
            True,
        )
        remove_buttons(bot_token, chat_id, message_id)
        return

    if result == "EXPIRED":
        answer_callback_query(
            bot_token,
            callback_id,
            "This proposal expired. No order was submitted.",
            True,
        )
        remove_buttons(bot_token, chat_id, message_id)
        return

    if result == "ALREADY_DECIDED":
        answer_callback_query(
            bot_token,
            callback_id,
            f"Already {proposal['status']}. No order was submitted.",
            True,
        )
        remove_buttons(bot_token, chat_id, message_id)
        return

    if result == "BLOCKED_BY_RISK_GATE":
        symbol = proposal["symbol"]

        answer_callback_query(
            bot_token,
            callback_id,
            f"APPROVAL BLOCKED: {symbol}",
            True,
        )

        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=(
                f"APPROVAL BLOCKED: {symbol}\n"
                f"Reason: {reason}\n"
                "The proposal remains pending. No order was submitted."
            ),
        )

        logger.warning(
            "Approval blocked for %s (%s): %s",
            symbol,
            proposal_id,
            reason,
        )
        return

    symbol = proposal["symbol"]

    append_decision(
        {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "proposal_id": proposal_id,
            "symbol": symbol,
            "decision": decision,
            "telegram_user_id": user.get("id"),
            "telegram_username": user.get("username"),
            "chat_id": chat_id,
            "telegram_message_id": message_id,
            "execution_status": "NOT_SUBMITTED",
            "approval_gate_result": reason,
        }
    )

    answer_callback_query(
        bot_token,
        callback_id,
        f"{decision}: {symbol} recorded.",
    )
    remove_buttons(bot_token, chat_id, message_id)

    if decision == "APPROVED":
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=format_paper_review(proposal),
            reply_markup=review_buttons(proposal_id, symbol),
        )
    else:
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=(
                f"REJECTED: {symbol}\n"
                f"Proposal ID: {proposal_id}\n"
                "Decision saved. No broker order was submitted."
            ),
        )

    logger.info("%s recorded for %s (%s)", decision, symbol, proposal_id)


def main() -> None:
    load_dotenv()
    cfg = load_config()

    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")

    if not bot_token or not chat_id:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env"
        )

    approval_limits = cfg.get("approval_limits", {})
    account_equity = float(cfg.get("approval_gate_account_equity", 0))

    if account_equity <= 0:
        raise RuntimeError(
            "Set approval_gate_account_equity to a positive value in config.yaml."
        )

    logger.info("Telegram listener started for chat %s", chat_id)
    logger.info("Approval limits: %s", approval_limits)
    logger.info("Approval gate equity: %.2f", account_equity)

    offset = None

    while True:
        try:
            updates = telegram_get_updates(bot_token, offset)

            for update in updates:
                offset = update["update_id"] + 1
                callback = update.get("callback_query")
                message = update.get("message")

                if callback:
                    handle_callback(
                        bot_token=bot_token,
                        expected_chat_id=chat_id,
                        approval_limits=approval_limits,
                        account_equity=account_equity,
                        callback=callback,
                        cfg=cfg,
                    )

                if message and message.get("text", "").startswith("/stage"):
                    handle_stage_command(
                        bot_token=bot_token,
                        expected_chat_id=chat_id,
                        cfg=cfg,
                        message=message,
                    )

        except requests.RequestException as exc:
            logger.exception("Telegram polling error: %s", exc)
            time.sleep(5)
        except Exception as exc:
            logger.exception("Unexpected listener error: %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    main()