import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path


import requests
import asyncio
import threading
from .proposals_runner import run_proposals_loop
from dotenv import load_dotenv

from .config import load_config
from .notifications import (
    answer_callback_query,
    edit_message_reply_markup,
    send_telegram_message,
)
from .paper_executor import (
    get_live_staged_order_status,
    submit_staged_order,
    transmit_staged_paper_order
)
from .paper_preflight import run_paper_preflight
from .proposal_store import (
    cancel_approved_proposal,
    confirm_paper_order,
    decide_proposal,
    load_registry,
    mark_staged_order_session_not_found,
    save_paper_preflight_result,
)
TRACKABLE_PAPER_STATUSES = {
    "PAPER_ORDER_STAGED",
    "PAPER_ORDER_SUBMITTED",
    "PAPER_ORDER_ACCEPTED",
    "PAPER_ORDER_ACTIVE",
    "PAPER_ORDER_PARTIALLY_FILLED",
}

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DECISIONS_FILE = DATA_DIR / "proposal_decisions.jsonl"
POLL_TIMEOUT_SECONDS = 30
GENERATE_LOCK = threading.Lock()


def append_decision(record: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    with DECISIONS_FILE.open("a", encoding="utf-8") as file:
        file.write(json.dumps(record) + "\n")


def handle_orderstatus_command(
    bot_token: str,
    expected_chat_id: str,
    cfg: dict,
    message: dict,
) -> None:
    """
    Handle /orderstatus.

    Read-only command. Finds the newest locally recorded staged paper order
    and reconciles it against the current IB Gateway session.
    """
    chat_id = str(message.get("chat", {}).get("id", ""))

    if chat_id != str(expected_chat_id):
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text="Unauthorized chat.",
        )
        return

    registry = load_registry()
    proposals = registry.get("proposals", {})

    staged = [
        (proposal_id, proposal)
        for proposal_id, proposal in proposals.items()
        if proposal.get("execution_status") in TRACKABLE_PAPER_STATUSES
    ]
    

    if not staged:
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text="No locally recorded staged paper orders were found.",
        )
        return

    proposal_id, proposal = max(
        staged,
        key=lambda item: (
            item[1].get("transmitted_at_utc")
            or item[1].get("staged_at_utc")
            or item[1].get("created_at_utc", "")
        ),
    )

    live = get_live_staged_order_status(proposal_id, cfg)

    gateway_text = {
        "FOUND": "FOUND",
        "NOT_FOUND_IN_CURRENT_SESSION": "NOT FOUND IN CURRENT SESSION",
        "ERROR": "CHECK ERROR",
        "BLOCKED": "BLOCKED",
    }.get(live.status, live.status)

    reply_markup = None

    if live.status == "NOT_FOUND_IN_CURRENT_SESSION":
        reply_markup = clear_local_stage_button(
            proposal_id,
            proposal.get("symbol", "ORDER"),
        )

        footer = (
            "This command is read-only. Gateway did not return this staged "
            "order in the current session.\n"
            "Use the button below only to clear the local staged-order record. "
            "It will not contact IB Gateway or change any broker order."
        )
    else:
        footer = (
            "This command is read-only. It did not place, transmit, modify, "
            "or cancel any order."
        )

    send_telegram_message(
        bot_token=bot_token,
        chat_id=chat_id,
        text=(
            "MOST RECENT TRACKED PAPER ORDER\n\n"
            f"Symbol: {proposal.get('symbol', 'Unknown')}\n"
            f"Recorded broker order ID: "
            f"{proposal.get('broker_order_id', 'Unknown')}\n"
            f"Lifecycle status: "
            f"{live.lifecycle_status if live.status == 'FOUND' else 'NOT_AVAILABLE'}\n"
            f"Filled: {live.filled_quantity}\n"
            f"Remaining: {live.remaining_quantity}\n"
            f"Average fill price: {live.avg_fill_price}\n"
            f"Local execution status: "
            f"{proposal.get('execution_status', 'Unknown')}\n"
            f"Local broker status: "
            f"{proposal.get('broker_order_status', 'Unknown')}\n"
            f"Created: {proposal.get('created_at_utc', 'Not recorded')}\n"
            f"Staged: {proposal.get('staged_at_utc', 'Not recorded')}\n"
            f"Transmitted: {proposal.get('transmitted_at_utc', 'Not transmitted')}\n\n" 
            f"Gateway reconciliation: {gateway_text}\n"
            f"Gateway detail: {live.detail}\n\n"
            
            f"{footer}"
        ),
        reply_markup=reply_markup,
    )

def handle_help_command(
    bot_token: str,
    expected_chat_id: str,
    message: dict,
) -> None:
    chat_id = str(message.get("chat", {}).get("id", ""))

    if chat_id != str(expected_chat_id):
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text="Unauthorized chat.",
        )
        return

    send_telegram_message(
        bot_token=bot_token,
        chat_id=chat_id,
        text=(
            "Commands:\n\n"
            "/generate - Scan the watchlist now\n"
            "/positions - Open positions and their stop/target orders\n"
            "/pnl - Today's and total profit/loss\n"
            "/stats - Everything the dashboard shows, from the same stats file\n"
            "/dashboard - Link to the view-only web dashboard\n"
            "/exits - Run the exit monitor now (protect, trail, exit)\n"
            "/rebalance - Bring the core S&P 500 holding to its target (if >2% off)\n"
            "/sweep - Move idle cash into T-bills (or sell T-bills if cash is short)\n"
            "/calls - Check covered calls on the core holding now\n"
            "/options - Bought calls: what is open and the result so far\n"
            "/status - Mode, schedule and kill switch\n"
            "/gateway - Is IB Gateway running and connected?\n"
            "/gateway_stop - Log out of IBKR so you can use the login elsewhere\n"
            "/gateway_start - Log back in\n"
            "/backup - Send a backup of the bot's records now\n"
            "/weekly - This week: live trading vs the backtest's rules\n"
            "/kill - Stop all new trading (stops/targets stay active)\n"
            "/resume - Turn trading back on\n\n"
            "Tap APPROVE on a proposal to check every risk limit and place "
            "a PAPER bracket order (limit buy + stop-loss + take-profit)."
        ),
    )


def handle_generate_command(
    bot_token: str,
    expected_chat_id: str,
    message: dict,
) -> None:
    chat_id = str(message.get("chat", {}).get("id", ""))

    if chat_id != str(expected_chat_id):
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text="Unauthorized chat.",
        )
        return

    if not GENERATE_LOCK.acquire(blocking=False):
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=(
                "A proposal scan is already running.\n"
                "Please wait for it to finish."
            ),
        )
        return

    logger.info("Starting proposal scan thread")

    from .market_hours import is_market_open

    closed_note = "" if is_market_open() else (
        "\n\nNOTE: the market is closed. Prices are from the last session, and an "
        "order you approve now waits for the next open."
    )

    send_telegram_message(
        bot_token=bot_token,
        chat_id=chat_id,
        text=(
            "Starting proposal scan...\n"
            "This connects to IB Gateway in read-only mode and may take a "
            "few moments." + closed_note
        ),
    )

    def run_scan():
        logger.info("Proposal scan thread started")

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        try:
            proposal_count = run_proposals_loop()

            if proposal_count:
                result_text = (
                    "Proposal scan complete.\n"
                    f"{proposal_count} proposal(s) were sent above with "
                    "approval buttons."
                )
            else:
                result_text = (
                    "Proposal scan complete.\n"
                    "No proposals passed the current strategy rules."
                )

            send_telegram_message(
                bot_token=bot_token,
                chat_id=chat_id,
                text=result_text,
            )
        except Exception:
            logger.exception("Proposal generation failed")
            send_telegram_message(
                bot_token=bot_token,
                chat_id=chat_id,
                text=(
                    "Proposal generation failed.\n"
                    "Check the listener terminal for the error details."
                ),
            )
        finally:
            try:
                loop.close()
            finally:
                GENERATE_LOCK.release()

    threading.Thread(target=run_scan, daemon=True).start()
    
def handle_clearstaged_command(
    bot_token: str,
    expected_chat_id: str,
    cfg: dict,
    message: dict,
) -> None:
    """
    Handle /clearstaged.

    Local bookkeeping only. It reconciles the newest staged local record
    first and clears it only when Gateway does not return the order in the
    current session.

    It does not cancel, transmit, modify, or create a broker order.
    """
    chat_id = str(message.get("chat", {}).get("id", ""))

    if chat_id != str(expected_chat_id):
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text="Unauthorized chat.",
        )
        return

    registry = load_registry()
    proposals = registry.get("proposals", {})

    staged = [
        (proposal_id, proposal)
        for proposal_id, proposal in proposals.items()
        if proposal.get("execution_status") == "PAPER_ORDER_STAGED"
    ]

    if not staged:
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text="No active locally staged paper orders were found to clear.",
        )
        return

    proposal_id, proposal = max(
        staged,
        key=lambda item: (
            item[1].get("transmitted_at_utc")
            or item[1].get("staged_at_utc")
            or item[1].get("created_at_utc", "")
        ),
    )

    live = get_live_staged_order_status(proposal_id, cfg)

    if live.status == "FOUND":
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=(
                f"LOCAL CLEAR BLOCKED: {proposal.get('symbol', 'Unknown')}\n"
                f"Broker order ID: "
                f"{proposal.get('broker_order_id', 'Unknown')}\n"
                "The order was returned by the current IB Gateway session.\n"
                "No local state was changed. This command does not cancel orders."
            ),
        )
        return

    if live.status != "NOT_FOUND_IN_CURRENT_SESSION":
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=(
                f"LOCAL CLEAR NOT PERFORMED: "
                f"{proposal.get('symbol', 'Unknown')}\n"
                f"Gateway reconciliation status: {live.status}\n"
                f"Detail: {live.detail}\n"
                "No local state was changed."
            ),
        )
        return

    result, updated_proposal = mark_staged_order_session_not_found(proposal_id)

    if result != "SAVED":
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=(
                f"LOCAL CLEAR FAILED: {proposal.get('symbol', 'Unknown')}\n"
                f"Status: {result}\n"
                "No broker-side action was performed."
            ),
        )
        return

    send_telegram_message(
        bot_token=bot_token,
        chat_id=chat_id,
        text=(
            f"LOCAL STAGED RECORD CLEARED: "
            f"{updated_proposal.get('symbol', 'Unknown')}\n"
            f"Broker order ID: "
            f"{updated_proposal.get('broker_order_id', 'Unknown')}\n"
            "Local execution status: PAPER_ORDER_SESSION_NOT_FOUND\n"
            "Gateway did not return this order in the current session.\n\n"
            "This was local bookkeeping only. No broker order was canceled, "
            "transmitted, modified, or created."
        ),
    )


def handle_stage_command(
    bot_token: str,
    expected_chat_id: str,
    cfg: dict,
    message: dict,
) -> None:
    """
    Handle /stage <proposal_id>.

    This is an optional manual/debug command. The standard workflow uses
    the STAGE PAPER button after a successful preflight.
    """
    chat_id = str(message.get("chat", {}).get("id", ""))
    text = message.get("text", "").strip()
    logger.info("Received Telegram message from chat %s: %r",message.get("chat", {}).get("id"),text,) 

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

    if result.status == "ALREADY_STAGED":
        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=(
                f"Proposal {proposal_id} ({result.symbol}) is already staged.\n"
                f"Broker order ID: {result.order_id}\n"
                "No new order was created."
            ),
        )
        return

    if result.status in {"NOT_FOUND", "NOT_READY", "BLOCKED", "ERROR"}:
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

    send_telegram_message(
        bot_token=bot_token,
        chat_id=chat_id,
        text=(
            f"Staged order created for {result.symbol}:\n"
            f"Proposal ID: {result.proposal_id}\n"
            f"Broker order ID: {result.order_id}\n"
            f"Status: {result.status}\n"
            f"Detail: {result.detail}\n"
            "This order is staged (transmit=False) and has NOT been sent "
            "to the market."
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


def stage_button(proposal_id: str, symbol: str) -> dict:
    return {
        "inline_keyboard": [
            [
                {
                    "text": f"STAGE PAPER {symbol}",
                    "callback_data": f"S:{proposal_id}",
                },
            ],
        ]
    }

def transmit_paper_button(proposal_id: str, symbol: str) -> dict:
    return {
        "text": f"TRANSMIT PAPER {symbol}",
        "callback_data": f"T:{proposal_id}",
    }

def clear_local_stage_button(proposal_id: str, symbol: str) -> dict:
    return {
        "inline_keyboard": [
            [
                {
                    "text": f"CLEAR LOCAL STAGED {symbol}",
                    "callback_data": f"L:{proposal_id}",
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

    if result == "HAS_BROKER_ORDER":
        answer_callback_query(bot_token, callback_id, reason, True)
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

    if preflight.get("passed"):
        result_text = (
            f"{overall}: {symbol}\n\n"
            f"{checks_text}\n\n"
            "No broker order was submitted.\n"
            "Tap STAGE PAPER below to create an untransmitted paper order."
        )
        reply_markup = stage_button(proposal_id, symbol)
    else:
        result_text = (
            f"{overall}: {symbol}\n\n"
            f"{checks_text}\n\n"
            "No broker order was submitted."
        )
        reply_markup = None

    send_telegram_message(
        bot_token=bot_token,
        chat_id=chat_id,
        text=result_text,
        reply_markup=reply_markup,
    )

    logger.info(
        "Paper confirmation recorded for %s (%s); preflight=%s",
        symbol,
        proposal_id,
        "PASSED" if preflight.get("passed") else "BLOCKED",
    )


def handle_stage_callback(
    bot_token: str,
    chat_id: str,
    message_id: int | None,
    callback_id: str,
    proposal_id: str,
    cfg: dict,
) -> None:
    result = submit_staged_order(proposal_id, cfg)

    if result.status == "ALREADY_STAGED":
        answer_callback_query(
            bot_token,
            callback_id,
            f"{result.symbol} is already staged.",
            True,
        )
        remove_buttons(bot_token, chat_id, message_id)

        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=(
                f"ALREADY STAGED: {result.symbol}\n"
                f"Proposal ID: {proposal_id}\n"
                f"Broker order ID: {result.order_id or 'Unknown'}\n"
                "No new broker order was created."
            ),
        )
        return

    if result.status in {"NOT_FOUND", "NOT_READY", "BLOCKED", "ERROR"}:
        answer_callback_query(
            bot_token,
            callback_id,
            f"Stage failed: {result.status}",
            True,
        )

        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=(
                f"STAGE FAILED: {result.symbol or proposal_id}\n"
                f"Status: {result.status}\n"
                f"Detail: {result.detail}"
            ),
        )
        return

    answer_callback_query(
        bot_token,
        callback_id,
        f"Staged: {result.symbol}",
    )
    remove_buttons(bot_token, chat_id, message_id)

    send_telegram_message(
        bot_token=bot_token,
        chat_id=chat_id,
        text=(
            f"STAGED: {result.symbol}\n"
            f"Broker order ID: {result.order_id}\n"
            f"Status: {result.status}\n"
            f"Detail: {result.detail}\n\n"
            "The order was created with transmit=False and was not sent "
            "to the market."
        ),
        reply_markup={
            "inline_keyboard": [
                [
                    {
                        "text": f"TRANSMIT PAPER {result.symbol}",
                        "callback_data": f"T:{proposal_id}",
                    },
                    {
                        "text": f"CLEAR LOCAL STAGED {result.symbol}",
                        "callback_data": f"L:{proposal_id}",
                    },
                ]
            ]
        },
    )

def handle_transmit_paper_callback(
    bot_token: str,
    chat_id: str,
    callback_id: str,
    proposal_id: str,
    cfg: dict,
) -> None:
    try:
        result = transmit_staged_paper_order(proposal_id, cfg)
    except Exception as exc:
        logger.exception("TRANSMIT FAILED %s", proposal_id)

        answer_callback_query(
            bot_token,
            callback_id,
            f"Transmit failed: {exc}",
            True,
        )
        return

    if result.status != "TRANSMITTED":
        answer_callback_query(
            bot_token,
            callback_id,
            f"Transmit failed: {result.status}",
            True,
        )

        send_telegram_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=(
                f"TRANSMIT FAILED: {result.symbol or proposal_id}\n"
                f"Status: {result.status}\n"
                f"Detail: {result.detail}"
            ),
        )
        return

    answer_callback_query(
        bot_token,
        callback_id,
        f"TRANSMITTED: {result.symbol}",
    )

    send_telegram_message(
        bot_token=bot_token,
        chat_id=chat_id,
        text=(
            "PAPER ORDER TRANSMITTED\n"
            f"Symbol: {result.symbol}\n"
            f"Proposal ID: {proposal_id}\n"
            f"Broker order ID: {result.order_id}\n"
            f"Gateway lifecycle: {result.lifecycle_status}\n\n"
            "Run /orderstatus to reconcile lifecycle."
        ),
    )

def handle_clearstaged_callback(
    bot_token: str,
    chat_id: str,
    message_id: int | None,
    callback_id: str,
    proposal_id: str,
) -> None:
    """
    Handle CLEAR LOCAL STAGED <SYMBOL>.

    Local bookkeeping only. It does not contact IB Gateway and does not
    cancel, transmit, modify, or create any broker order.
    """
    result, proposal = mark_staged_order_session_not_found(proposal_id)

    if result == "NOT_FOUND":
        answer_callback_query(
            bot_token,
            callback_id,
            "Proposal not found.",
            True,
        )
        remove_buttons(bot_token, chat_id, message_id)
        return

    if result == "NOT_STAGED":
        answer_callback_query(
            bot_token,
            callback_id,
            "This proposal is no longer an active staged record.",
            True,
        )
        remove_buttons(bot_token, chat_id, message_id)
        return

    if result != "SAVED":
        answer_callback_query(
            bot_token,
            callback_id,
            f"Local cleanup failed: {result}",
            True,
        )
        return

    symbol = proposal.get("symbol", "Unknown")
    broker_order_id = proposal.get("broker_order_id", "Unknown")

    answer_callback_query(
        bot_token,
        callback_id,
        f"Local record cleared: {symbol}",
    )
    remove_buttons(bot_token, chat_id, message_id)

    send_telegram_message(
        bot_token=bot_token,
        chat_id=chat_id,
        text=(
            f"LOCAL STAGED RECORD CLEARED: {symbol}\n"
            f"Broker order ID: {broker_order_id}\n"
            "Local execution status: PAPER_ORDER_SESSION_NOT_FOUND\n"
            "This action changed local bookkeeping only.\n\n"
            "No broker order was canceled, transmitted, modified, or created."
        ),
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

    if action_code in {"OA", "OR"} and proposal_id:
        from . import option_trades

        answer_callback_query(bot_token, callback_id,
                              "Checking limits and placing the order..." if action_code == "OA" else "Skipped.")
        remove_buttons(bot_token, chat_id, message_id)
        run_in_thread(bot_token, chat_id, "Option trade",
                      (lambda: option_trades.approve(proposal_id, load_config())) if action_code == "OA"
                      else (lambda: option_trades.reject(proposal_id)))
        return

    if action_code not in {"A", "R", "C", "F", "S", "L", "T"} or not proposal_id:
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

    if action_code == "S":
        handle_stage_callback(
            bot_token=bot_token,
            chat_id=chat_id,
            message_id=message_id,
            callback_id=callback_id,
            proposal_id=proposal_id,
            cfg=cfg,
        )
        return

    if action_code == "T":
        handle_transmit_paper_callback(
            bot_token=bot_token,
            chat_id=chat_id,
            callback_id=callback_id,
            proposal_id=proposal_id,
            cfg=cfg,
        )

    if action_code == "L":
        handle_clearstaged_callback(
            bot_token=bot_token,
            chat_id=chat_id,
            message_id=message_id,
            callback_id=callback_id,
            proposal_id=proposal_id,
        )
        return

    if action_code == "A":
        handle_one_tap_approve(bot_token, chat_id, message_id, callback_id, proposal_id, user, cfg)
        return

    decision = "REJECTED"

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


def handle_one_tap_approve(bot_token, chat_id, message_id, callback_id, proposal_id, user, cfg) -> None:
    """APPROVE: risk checks + bracket order in one step, off the polling thread."""
    answer_callback_query(bot_token, callback_id, "Checking risk limits and placing the order...")
    remove_buttons(bot_token, chat_id, message_id)

    def work():
        try:
            from .execution import approve_and_execute

            result = approve_and_execute(proposal_id, load_config(), user.get("id"), user.get("username"))
            text = result.message()
        except Exception as exc:
            logger.exception("One-tap approval failed for %s", proposal_id)
            text = f"ERROR placing order: {type(exc).__name__}: {exc}"
        append_decision({
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "proposal_id": proposal_id,
            "decision": "APPROVED",
            "telegram_user_id": user.get("id"),
            "telegram_username": user.get("username"),
            "result": text,
        })
        send_telegram_message(bot_token=bot_token, chat_id=chat_id, text=text)

    threading.Thread(target=work, name="approve", daemon=True).start()


def run_in_thread(bot_token: str, chat_id: str, label: str, fn, reply_markup: dict | None = None) -> None:
    """Run a slow broker command without blocking Telegram polling."""
    def work():
        asyncio.set_event_loop(asyncio.new_event_loop())
        try:
            text = fn()
        except Exception as exc:
            logger.exception("%s failed", label)
            text = f"{label} failed: {type(exc).__name__}: {exc}"
        send_telegram_message(bot_token=bot_token, chat_id=chat_id, text=text or f"{label}: done.",
                              reply_markup=reply_markup)

    threading.Thread(target=work, name=label, daemon=True).start()


def handle_simple_command(text: str, bot_token: str, chat_id: str) -> bool:
    """New commands. Returns True if handled."""
    from . import safety

    cmd = text.split()[0].split("@")[0].lower()

    if cmd == "/positions":
        from .reports import positions_text, snapshot

        run_in_thread(bot_token, chat_id, "Positions", lambda: positions_text(snapshot(load_config())))
    elif cmd == "/pnl":
        from .reports import pnl_text, snapshot

        run_in_thread(bot_token, chat_id, "P&L", lambda: pnl_text(snapshot(load_config())))
    elif cmd == "/stats":
        from .notifications import with_dashboard_button
        from .stats import read_stats, refresh_stats, stats_text

        def stats_reply():
            refresh_stats(load_config())       # same file the dashboard reads
            return stats_text(read_stats())

        run_in_thread(bot_token, chat_id, "Stats", stats_reply, reply_markup=with_dashboard_button())
    elif cmd == "/dashboard":
        from .notifications import dashboard_url, with_dashboard_button

        send_telegram_message(
            bot_token=bot_token, chat_id=chat_id,
            text="Your dashboard (view-only):" if dashboard_url()
            else "No dashboard address yet. Add DASHBOARD_URL=https://... to .env and restart the bot.",
            reply_markup=with_dashboard_button())
    elif cmd == "/exits":
        from .exit_monitor import run_exit_monitor

        def go():
            events = run_exit_monitor(
                load_config(),
                notify=lambda t: send_telegram_message(bot_token=bot_token, chat_id=chat_id, text=t),
            )
            return "Exit monitor: all positions checked, nothing to change." if not events \
                else f"Exit monitor: {len(events)} action(s), see above."

        run_in_thread(bot_token, chat_id, "Exit monitor", go)
    elif cmd == "/rebalance":
        from .allocator import rebalance_core

        run_in_thread(bot_token, chat_id, "Core rebalance",
                      lambda: rebalance_core(load_config(), force="force" in text.lower()))
    elif cmd in ("/gateway", "/gateway_stop", "/gateway_start"):
        from . import gateway_control as gw

        if cmd == "/gateway_start":
            send_telegram_message(bot_token=bot_token, chat_id=chat_id,
                                  text="Starting IB Gateway. Logging in takes 1-2 minutes...")
        fn = {"/gateway": lambda: gw.status_text(load_config()),
              "/gateway_stop": gw.stop_gateway,
              "/gateway_start": lambda: gw.start_gateway(load_config())}[cmd]
        run_in_thread(bot_token, chat_id, "Gateway", fn)
    elif cmd == "/weekly":
        from .weekly_report import weekly_report

        run_in_thread(bot_token, chat_id, "Weekly check", lambda: weekly_report(load_config()))
    elif cmd == "/backup":
        from .backup import run_backup

        run_in_thread(bot_token, chat_id, "Backup", lambda: run_backup(load_config()))
    elif cmd == "/options":
        from .option_trades import options_text

        run_in_thread(bot_token, chat_id, "Options", lambda: options_text(load_config()))
    elif cmd == "/calls":
        from .covered_calls import manage_calls

        run_in_thread(bot_token, chat_id, "Covered calls",
                      lambda: manage_calls(load_config(), sell=not safety.stop_file_present()))
    elif cmd == "/sweep":
        from .allocator import sweep_cash

        run_in_thread(bot_token, chat_id, "Cash sweep", lambda: sweep_cash(load_config()))
    elif cmd == "/kill":
        safety.STOP_FILE.write_text(f"Stopped from Telegram at {datetime.now(timezone.utc).isoformat()}\n")
        send_telegram_message(bot_token=bot_token, chat_id=chat_id, text=(
            "KILL SWITCH ON. No new scans or orders.\n"
            "Existing stop-loss and take-profit orders stay active in IBKR.\n"
            "Send /resume to turn trading back on."))
        from .stats import refresh_later

        refresh_later(load_config, 0.5)
    elif cmd == "/resume":
        if safety.STOP_FILE.exists():
            safety.STOP_FILE.unlink()
        send_telegram_message(bot_token=bot_token, chat_id=chat_id, text="Trading resumed. Kill switch is off.")
        from .stats import refresh_later

        refresh_later(load_config, 0.5)
    elif cmd == "/status":
        from .notifications import with_dashboard_button

        cfg = load_config()
        auto = cfg.get("automation", {})
        send_telegram_message(bot_token=bot_token, chat_id=chat_id, reply_markup=with_dashboard_button(), text=(
            f"Kill switch: {'ON' if safety.stop_file_present() else 'off'}\n"
            f"Mode: {'AUTO (orders placed without asking)' if auto.get('auto_execute') else 'one-tap approval'}\n"
            f"Stock scan: {auto.get('scan_time', '09:45')} New York time (afternoon scan: 3 h earlier on half days)"
            + (f", then every {auto['scan_every_minutes']} min\n" if auto.get("scan_every_minutes") else "\n")
            + f"Exit monitor: every {auto.get('monitor_every_minutes', 5)} min in market hours\n"
            f"Summary: {auto.get('summary_time', '16:10')} New York time\n"
            f"Strategy: {cfg.get('strategy', {}).get('name')}\n"
            f"Core: {cfg.get('portfolio', {}).get('core_spy_pct', 0)}% in "
            f"{cfg.get('portfolio', {}).get('core_symbol', 'VOO')} (rebalanced 1st trading day, 10:00; retried through the 7th)\n"
            f"Idle cash: {cfg.get('portfolio', {}).get('idle_cash', 'none')} (sweep 15:45)"))
    else:
        return False
    return True


def main(stop_event: threading.Event | None = None) -> None:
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

    while not (stop_event and stop_event.is_set()):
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
                    from .stats import refresh_later

                    refresh_later(load_config)  # dashboard shows the decision within seconds

                if message:
                    text = message.get("text", "").strip()
                    from_chat = str(message.get("chat", {}).get("id", ""))

                    if text.startswith("/") and from_chat != str(chat_id):
                        logger.warning("Ignoring command from unauthorized chat %s", from_chat)
                        continue

                    if text.startswith("/") and handle_simple_command(text, bot_token, chat_id):
                        pass

                    elif text.startswith("/stage"):
                        handle_stage_command(
                            bot_token=bot_token,
                            expected_chat_id=chat_id,
                            cfg=cfg,
                            message=message,
                        )

                    elif text.startswith("/orderstatus"):
                        handle_orderstatus_command(
                            bot_token=bot_token,
                            expected_chat_id=chat_id,
                            cfg=cfg,
                            message=message,
                        )

                    elif text.startswith("/clearstaged"):
                        handle_clearstaged_command(
                            bot_token=bot_token,
                            expected_chat_id=chat_id,
                            cfg=cfg,
                            message=message,
                        )

                    elif text.startswith("/generate"):
                        logger.info("Received /generate command")
                        handle_generate_command(
                            bot_token=bot_token,
                            expected_chat_id=chat_id,
                            message=message,
                        )

                    elif text.startswith("/help"):
                        handle_help_command(
                            bot_token=bot_token,
                            expected_chat_id=chat_id,
                            message=message,
                        )

                    else:
                        send_telegram_message(
                            bot_token=bot_token,
                            chat_id=chat_id,
                            text=(
                                "Unknown command.\n"
                                "Send /help for available commands."
                            ),
                        )

        except requests.RequestException as exc:
            logger.exception("Telegram polling error: %s", exc)
            time.sleep(5)

        except Exception as exc:
            logger.exception("Unexpected listener error: %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    from .logsetup import setup_logging

    setup_logging("telegram_listener")
    main()