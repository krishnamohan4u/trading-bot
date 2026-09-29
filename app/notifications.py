import logging
import requests
from typing import Optional

logger = logging.getLogger(__name__)

def send_telegram_message(bot_token: str, chat_id: str, text: str, parse_mode: str = "Markdown") -> Optional[dict]:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": parse_mode,
    }
    try:
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        logger.error(f"Failed to send Telegram message: {e}")
        return None

def format_proposal_message(proposal_dict: dict) -> str:
    p = proposal_dict
    lines = [
        "?? *New Trade Proposal*",
        f"*Symbol:* {p['symbol']}",
        f"*Side:* {p['side']}",
        f"*Entry:* {p['entry_price']}",
        f"*Stop:* {p['stop_price']}",
    ]
    if p.get("target_price"):
        lines.append(f"*Target:* {p['target_price']}")
    lines += [
        f"*Size:* {p['size']} shares",
        f"*Risk:* {p['risk_usd']:.2f} USD ({p['risk_pct']:.2f}%)",
        f"*Rationale:* {p['rationale']}",
        "",
        "Reply with: APPROVE " + p["id"] + " or REJECT " + p["id"] + "",
    ]
    return "\n".join(lines)
