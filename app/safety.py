"""Pure safety rules. No broker or network access, so they are easy to test."""
import math
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

STOP_FILE = Path(__file__).resolve().parent.parent / "STOP"
MARKET_TZ = ZoneInfo("America/New_York")


def stop_file_present() -> bool:
    return STOP_FILE.exists()


def staged_today(registry: dict, now: datetime) -> int:
    """Orders staged during the current New York calendar day, even if later cleared."""
    today = now.astimezone(MARKET_TZ).date()
    return sum(
        1
        for p in registry.get("proposals", {}).values()
        if p.get("staged_at_utc")
        and datetime.fromisoformat(p["staged_at_utc"]).astimezone(MARKET_TZ).date() == today
    )


def occupied_symbols(registry: dict, broker_symbols: set) -> set:
    """Symbols holding a position slot: broker positions/orders plus local staged orders."""
    staged = {
        str(p.get("symbol", "")).upper()
        for p in registry.get("proposals", {}).values()
        if p.get("status") == "APPROVED"
        and p.get("execution_status") == "PAPER_ORDER_STAGED"
    }
    return staged | {s.upper() for s in broker_symbols}


def daily_loss_pct(equity: float, daily_pnl: float) -> float:
    """Today's loss as a percentage of equity at the start of the day."""
    start = equity - daily_pnl
    if not math.isfinite(start) or start <= 0:
        raise ValueError("Cannot compute daily loss from these account values.")
    return max(0.0, -daily_pnl / start * 100.0)


def position_value(proposal: dict) -> float:
    return float(proposal["entry_price"]) * int(proposal["size"])


def cap_size(size: int, equity: float, entry: float, max_position_pct: float) -> int:
    if entry <= 0 or equity <= 0:
        return 0
    return max(0, min(size, int(equity * max_position_pct / 100.0 / entry)))
