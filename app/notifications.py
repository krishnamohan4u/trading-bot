import logging
import os
from typing import Optional

import requests

logger = logging.getLogger(__name__)


def telegram_api(bot_token: str, method: str, payload: dict) -> Optional[dict]:
    url = f"https://api.telegram.org/bot{bot_token}/{method}"

    try:
        response = requests.post(url, json=payload, timeout=20)
        response.raise_for_status()

        result = response.json()

        if not result.get("ok"):
            logger.error("Telegram %s returned an error: %s", method, result)
            return None

        return result

    except requests.RequestException as exc:
        logger.exception("Telegram %s failed: %s", method, exc)
        return None


def send_telegram_message(
    bot_token: str,
    chat_id: str,
    text: str,
    parse_mode: Optional[str] = None,
    reply_markup: Optional[dict] = None,
) -> Optional[dict]:
    payload = {
        "chat_id": chat_id,
        "text": text,
    }

    if parse_mode:
        payload["parse_mode"] = parse_mode

    if reply_markup:
        payload["reply_markup"] = reply_markup

    return telegram_api(bot_token, "sendMessage", payload)


def account_risk_lines(p: dict) -> list[str]:
    """Correlation and stress-test lines for a proposal (empty for older proposals)."""
    lines = []
    if p.get("size_note"):
        lines.append(f"Size {p['size_note']}")
    group = p.get("correlated_with")
    if group:
        names = ", ".join(f"{g['symbol']} {g['correlation']:.2f}" for g in group)
        lines.append(f"Moves with: {names}")
        if p.get("correlated_risk_pct") is not None:
            lines.append(f"Together they risk {p['correlated_risk_pct']:.2f}% of the account")
    elif group is not None:
        lines.append("Moves with: none of your positions")
    stress = p.get("stress")
    if stress:
        beta = p.get("beta")
        lines.append("")
        lines.append("If SPY drops tomorrow, whole account"
                     + (f" (this stock's beta {beta:.2f})" if beta is not None else "") + ":")
        for s in stress:
            pct = f" ({s['loss_pct']:.1f}%)" if s.get("loss_pct") is not None else ""
            lines.append(f"  SPY -{s['drop_pct']:g}%: about -{s['loss_usd']:,.0f} USD{pct}")
        lines.append("  A gap can open past a stop, so this assumes nothing is sold first.")
    return lines


def format_proposal_message(proposal_dict: dict, auto: bool = False) -> str:
    p = proposal_dict
    symbol = p["symbol"]
    company_name = p.get("company_name", symbol)

    lines = [
        f"{'AUTO TRADE' if auto else 'NEW TRADE PROPOSAL'}: {symbol}",
        company_name,
        "",
        f"Side: {p['side']}",
        f"Entry: {p['entry_price']:.2f}",
        f"Stop: {p['stop_price']:.2f}",
    ]

    if p.get("target_price") is not None:
        lines.append(f"Target: {p['target_price']:.2f}")

    lines.extend([
        f"Size: {p['size']} shares (~{p['size'] * p['entry_price']:,.0f} USD)",
        f"Risk: {p['risk_usd']:,.2f} USD ({p['risk_pct']:.2f}%)",
    ])
    lines.extend(account_risk_lines(p))
    lines.extend([
        "",
        f"Rationale: {p['rationale']}",
    ])

    if not auto:
        lines.extend([
            "",
            "APPROVE checks every risk limit, then places the PAPER bracket order",
            "(limit buy + stop-loss + take-profit) in one step. No real money.",
        ])

    return "\n".join(lines)


def dashboard_url() -> Optional[str]:
    """DASHBOARD_URL from .env, e.g. https://trades.example.com. https only."""
    url = os.getenv("DASHBOARD_URL", "").strip()
    return url if url.startswith("https://") else None


def with_dashboard_button(reply_markup: Optional[dict] = None) -> Optional[dict]:
    """Add an "Open dashboard" link row. A link only: it cannot trade."""
    url = dashboard_url()
    if not url:
        return reply_markup
    rows = list((reply_markup or {}).get("inline_keyboard", []))
    rows.append([{"text": "Open dashboard", "url": url}])
    return {**(reply_markup or {}), "inline_keyboard": rows}


def proposal_buttons(proposal_id: str, symbol: str) -> dict:
    return with_dashboard_button({
        "inline_keyboard": [
            [
                {
                    "text": f"APPROVE {symbol}",
                    "callback_data": f"A:{proposal_id}",
                },
                {
                    "text": f"REJECT {symbol}",
                    "callback_data": f"R:{proposal_id}",
                },
            ]
        ]
    })


def answer_callback_query(
    bot_token: str,
    callback_query_id: str,
    text: str,
    show_alert: bool = False,
) -> Optional[dict]:
    return telegram_api(
        bot_token,
        "answerCallbackQuery",
        {
            "callback_query_id": callback_query_id,
            "text": text,
            "show_alert": show_alert,
        },
    )


def edit_message_reply_markup(
    bot_token: str,
    chat_id: str,
    message_id: int,
    reply_markup: dict,
) -> Optional[dict]:
    return telegram_api(
        bot_token,
        "editMessageReplyMarkup",
        {
            "chat_id": chat_id,
            "message_id": message_id,
            "reply_markup": reply_markup,
        },
    )
