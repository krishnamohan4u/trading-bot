import functools
import json
import os
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
PROPOSALS_FILE = DATA_DIR / "proposals.json"
DEFAULT_EXPIRY_MINUTES = 30


# The scan, Telegram approvals and the exit monitor run in different threads.
# Each change reads, edits and rewrites the whole file, so only one may run at a time.
_REGISTRY_LOCK = threading.RLock()


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _REGISTRY_LOCK:
            return fn(*args, **kwargs)
    return wrapper


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat()


def parse_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))

def update_paper_order_lifecycle(
    proposal_id: str,
    lifecycle_status: str,
    broker_status: str,
    filled_quantity: float,
    remaining_quantity: float,
    avg_fill_price: float,
    detail: str,
) -> tuple[str, dict | None]:
    registry = load_registry()
    proposal = registry.get("proposals", {}).get(proposal_id)

    if not proposal:
        return "NOT_FOUND", None

    if proposal.get("execution_status") not in {
        "PAPER_ORDER_STAGED",
        "PAPER_ORDER_SUBMITTED",
        "PAPER_ORDER_ACCEPTED",
        "PAPER_ORDER_PARTIALLY_FILLED",
        "PAPER_ORDER_ACTIVE",
    }:
        return "NOT_TRACKED", proposal

    proposal["execution_status"] = lifecycle_status
    proposal["broker_order_status"] = broker_status
    proposal["filled_quantity"] = filled_quantity
    proposal["remaining_quantity"] = remaining_quantity
    proposal["avg_fill_price"] = avg_fill_price
    proposal["last_gateway_detail"] = detail
    proposal["order_status_updated_at_utc"] = utc_now_iso()

    atomic_write_json(PROPOSALS_FILE, registry)
    return "SAVED", proposal

@_locked
def mark_proposal_as_staged(
    proposal_id: str,
    broker_order_id: int,
    stop_order_id: Optional[int] = None,
) -> tuple[str, dict]:
    """
    Mark a proposal as having a staged broker order.
    Returns (status, updated_proposal).
    """
    registry = load_registry()
    proposal = registry["proposals"].get(proposal_id)

    if not proposal:
        return "NOT_FOUND", {}

    proposal["broker_order_id"] = broker_order_id
    proposal["broker_stop_order_id"] = stop_order_id
    proposal["broker_order_status"] = "STAGED"
    proposal["execution_status"] = "PAPER_ORDER_STAGED"
    proposal["staged_at_utc"] = utc_now_iso()

    save_registry(registry)

    return "SAVED", proposal

@_locked
def mark_proposal_transmitted(
    proposal_id: str,
    broker_order_id: int,
    broker_status: str = "SUBMITTED",
):
    registry = load_registry()
    proposal = registry.get("proposals", {}).get(proposal_id)

    if proposal is None:
        raise ValueError("Proposal not found.")

    previous_order_id = proposal.get("broker_order_id")
    if previous_order_id is not None and previous_order_id != broker_order_id:
        proposal["staged_broker_order_id"] = previous_order_id

    proposal["broker_order_id"] = broker_order_id
    proposal["broker_order_status"] = broker_status
    proposal["execution_status"] = "PAPER_ORDER_SUBMITTED"
    proposal["transmitted_at_utc"] = datetime.now(timezone.utc).isoformat()

    save_registry(registry)
    return proposal

def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f"{path.stem}_",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            json.dump(payload, temp_file, indent=2)
            temp_file.flush()
            os.fsync(temp_file.fileno())
            temp_path = Path(temp_file.name)

        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink()


def load_registry() -> dict:
    if not PROPOSALS_FILE.exists():
        return {"proposals": {}}

    with PROPOSALS_FILE.open("r", encoding="utf-8-sig") as file:
        registry = json.load(file)

    if not isinstance(registry, dict):
        raise ValueError("Proposal registry must be a JSON object.")

    registry.setdefault("proposals", {})
    return registry


def save_registry(registry: dict) -> None:
    atomic_write_json(PROPOSALS_FILE, registry)


def expire_pending_proposals(registry: dict) -> list[str]:
    expired_ids = []
    now = utc_now()

    for proposal_id, proposal in registry["proposals"].items():
        if proposal.get("status") != "PENDING":
            continue

        expires_at = proposal.get("expires_at_utc")
        if not expires_at:
            continue

        if parse_datetime(expires_at) <= now:
            proposal["status"] = "EXPIRED"
            proposal["expired_at_utc"] = utc_now_iso()
            expired_ids.append(proposal_id)

    return expired_ids

@_locked
def mark_staged_order_session_not_found(
    proposal_id: str,
) -> tuple[str, dict]:
    """
    Local bookkeeping only.

    Marks a locally staged paper order as not found in the current
    IB Gateway session. This does NOT contact IB Gateway and does NOT
    cancel, transmit, modify, or create any broker order.
    """
    registry = load_registry()
    proposal = registry.get("proposals", {}).get(proposal_id)

    if not proposal:
        return "NOT_FOUND", {}

    if proposal.get("execution_status") != "PAPER_ORDER_STAGED":
        return "NOT_STAGED", proposal

    proposal["execution_status"] = "PAPER_ORDER_SESSION_NOT_FOUND"
    proposal["broker_order_status"] = "NOT_FOUND_IN_CURRENT_SESSION"
    proposal["session_not_found_at_utc"] = utc_now_iso()

    save_registry(registry)

    return "SAVED", proposal

@_locked
def save_proposal(
    proposal: dict,
    expiry_minutes: int = DEFAULT_EXPIRY_MINUTES,
) -> dict:
    registry = load_registry()
    changed = bool(expire_pending_proposals(registry))

    proposal_id = proposal["id"]
    existing = registry["proposals"].get(proposal_id)

    if existing is not None:
        if changed:
            save_registry(registry)
        return existing

    created_at = utc_now()
    expires_at = created_at + timedelta(minutes=expiry_minutes)

    record = {
        **proposal,
        "status": "PENDING",
        "created_at_utc": created_at.isoformat(),
        "expires_at_utc": expires_at.isoformat(),
        "decision": None,
        "decision_at_utc": None,
        "decision_by_telegram_user_id": None,
        "decision_by_telegram_username": None,
        "canceled_at_utc": None,
        "canceled_by_telegram_user_id": None,
        "canceled_by_telegram_username": None,
        "paper_confirmation_at_utc": None,
        "paper_confirmation_by_telegram_user_id": None,
        "paper_confirmation_by_telegram_username": None,
        "paper_preflight_status": None,
        "paper_preflight_at_utc": None,
        "paper_preflight_result": None,
        "execution_status": "NOT_SUBMITTED",
        "telegram_chat_id": None,
        "telegram_message_id": None,
    }

    registry["proposals"][proposal_id] = record
    save_registry(registry)
    return record


@_locked
def attach_telegram_message(
    proposal_id: str,
    chat_id: str,
    message_id: int,
) -> Optional[dict]:
    registry = load_registry()
    changed = bool(expire_pending_proposals(registry))

    proposal = registry["proposals"].get(proposal_id)
    if proposal is None:
        if changed:
            save_registry(registry)
        return None

    proposal["telegram_chat_id"] = str(chat_id)
    proposal["telegram_message_id"] = int(message_id)

    save_registry(registry)
    return proposal


PRE_SUBMISSION_STATUSES = {"NOT_SUBMITTED", "PAPER_CONFIRMATION_RECORDED"}
WORKING_ORDER_STATUSES = {
    "PAPER_ORDER_STAGED",
    "PAPER_ORDER_SUBMITTED",
    "PAPER_ORDER_ACCEPTED",
    "PAPER_ORDER_ACTIVE",
    "PAPER_ORDER_PARTIALLY_FILLED",
    "PAPER_SUBMITTED",
    "PAPER_PARTIALLY_FILLED",
}
FILLED_STATUSES = {"PAPER_ORDER_FILLED", "PAPER_FILLED"}
ACTIVE_EXECUTION_STATUSES = PRE_SUBMISSION_STATUSES | WORKING_ORDER_STATUSES | FILLED_STATUSES


def _ny_date(dt: datetime):
    from zoneinfo import ZoneInfo

    return dt.astimezone(ZoneInfo("America/New_York")).date()


def active_approved_proposals(registry: dict) -> list[dict]:
    """Approved proposals that still use risk capacity.

    - Not yet sent: active until the proposal window expires.
    - Entry order working: active on the day it was sent (entries are DAY
      orders, so an unfilled one is gone after that session).
    - Filled: active until the exit monitor records the position as closed.
    """
    now = utc_now()

    def is_stale(proposal: dict) -> bool:
        status = proposal.get("execution_status")
        if status in PRE_SUBMISSION_STATUSES:
            expires_at = proposal.get("expires_at_utc")
            if expires_at:
                return parse_datetime(expires_at) <= now
            created_at = proposal.get("created_at_utc") or proposal.get("created_at")
            if not created_at:
                return True
            return parse_datetime(created_at) <= now - timedelta(days=1)
        if status in WORKING_ORDER_STATUSES:
            sent = (
                proposal.get("transmitted_at_utc")
                or proposal.get("staged_at_utc")
                or proposal.get("created_at_utc")
                or proposal.get("created_at")
            )
            return not sent or _ny_date(parse_datetime(sent)) < _ny_date(now)
        return False

    return [
        proposal
        for proposal in registry["proposals"].values()
        if proposal.get("status") == "APPROVED"
        and proposal.get("execution_status") in ACTIVE_EXECUTION_STATUSES
        and not is_stale(proposal)
    ]


@_locked
def update_proposal_fields(proposal_id: str, **fields) -> Optional[dict]:
    registry = load_registry()
    proposal = registry["proposals"].get(proposal_id)
    if proposal is None:
        return None
    proposal.update(fields)
    save_registry(registry)
    return proposal


def managed_proposals(registry: dict, statuses: set) -> list[dict]:
    """Proposals placed by the bracket executor (not legacy records) in `statuses`."""
    return [
        p
        for p in registry["proposals"].values()
        if p.get("managed") and p.get("execution_status") in statuses
    ]

def approval_gate(
    registry: dict,
    candidate: dict,
    limits: dict,
    account_equity: float,
) -> tuple[bool, str]:
    approved = active_approved_proposals(registry)

    max_approved = int(limits.get("max_approved_proposals", 3))
    max_risk_pct = float(limits.get("max_total_approved_risk_pct", 4.5))
    block_duplicates = bool(limits.get("block_duplicate_symbols", True))

    if len(approved) >= max_approved:
        return (
            False,
            f"Approval limit reached: {len(approved)}/{max_approved} active approvals.",
        )

    if block_duplicates:
        candidate_symbol = str(candidate.get("symbol", "")).upper()

        for proposal in approved:
            if str(proposal.get("symbol", "")).upper() == candidate_symbol:
                return (
                    False,
                    f"Duplicate active approval blocked for {candidate_symbol}.",
                )

    total_risk_usd = sum(
        float(proposal.get("risk_usd", 0.0))
        for proposal in approved
    )
    candidate_risk_usd = float(candidate.get("risk_usd", 0.0))
    proposed_total_risk_usd = total_risk_usd + candidate_risk_usd

    if account_equity <= 0:
        return False, "Account equity must be greater than zero."

    proposed_total_risk_pct = (
        proposed_total_risk_usd / account_equity
    ) * 100.0

    if proposed_total_risk_pct > max_risk_pct:
        return (
            False,
            "Combined approved risk would be "
            f"{proposed_total_risk_pct:.2f}% "
            f"(limit {max_risk_pct:.2f}%).",
        )

    return (
        True,
        "Approval permitted: "
        f"{len(approved) + 1}/{max_approved} active approvals; "
        f"combined risk {proposed_total_risk_pct:.2f}%.",
    )


@_locked
def decide_proposal(
    proposal_id: str,
    decision: str,
    telegram_user_id: Optional[int],
    telegram_username: Optional[str],
    approval_limits: Optional[dict] = None,
    account_equity: Optional[float] = None,
) -> tuple[str, Optional[dict], str]:
    if decision not in {"APPROVED", "REJECTED"}:
        raise ValueError("Decision must be APPROVED or REJECTED.")

    registry = load_registry()
    changed = bool(expire_pending_proposals(registry))
    proposal = registry["proposals"].get(proposal_id)

    if proposal is None:
        if changed:
            save_registry(registry)
        return "NOT_FOUND", None, "Proposal was not found."

    if proposal.get("status") == "EXPIRED":
        if changed:
            save_registry(registry)
        return "EXPIRED", proposal, "Proposal has expired."

    if proposal.get("status") != "PENDING":
        if changed:
            save_registry(registry)
        return (
            "ALREADY_DECIDED",
            proposal,
            f"Proposal is already {proposal.get('status')}.",
        )

    if decision == "APPROVED":
        allowed, reason = approval_gate(
            registry=registry,
            candidate=proposal,
            limits=approval_limits or {},
            account_equity=float(account_equity or 0),
        )

        if not allowed:
            if changed:
                save_registry(registry)
            return "BLOCKED_BY_RISK_GATE", proposal, reason

    proposal["status"] = decision
    proposal["decision"] = decision
    proposal["decision_at_utc"] = utc_now_iso()
    proposal["decision_by_telegram_user_id"] = telegram_user_id
    proposal["decision_by_telegram_username"] = telegram_username
    proposal["execution_status"] = "NOT_SUBMITTED"

    save_registry(registry)
    return "RECORDED", proposal, "Decision recorded."


@_locked
def confirm_paper_order(
    proposal_id: str,
    telegram_user_id: Optional[int],
    telegram_username: Optional[str],
) -> tuple[str, Optional[dict], str]:
    registry = load_registry()
    changed = bool(expire_pending_proposals(registry))
    proposal = registry["proposals"].get(proposal_id)

    if proposal is None:
        if changed:
            save_registry(registry)
        return "NOT_FOUND", None, "Proposal was not found."

    if proposal.get("status") != "APPROVED":
        if changed:
            save_registry(registry)
        return (
            "NOT_APPROVED",
            proposal,
            f"Only APPROVED proposals can be paper-confirmed; current status is {proposal.get('status')}.",
        )

    if proposal.get("execution_status") == "PAPER_CONFIRMATION_RECORDED":
        if changed:
            save_registry(registry)
        return (
            "ALREADY_CONFIRMED",
            proposal,
            "Paper confirmation was already recorded. No order was submitted.",
        )

    # Never rewind a proposal that has already moved past confirmation,
    # otherwise it could be staged a second time.
    if proposal.get("execution_status") != "NOT_SUBMITTED":
        if changed:
            save_registry(registry)
        return (
            "NOT_APPROVED",
            proposal,
            f"Cannot confirm from execution_status={proposal.get('execution_status')}.",
        )

    proposal["execution_status"] = "PAPER_CONFIRMATION_RECORDED"
    proposal["paper_confirmation_at_utc"] = utc_now_iso()
    proposal["paper_confirmation_by_telegram_user_id"] = telegram_user_id
    proposal["paper_confirmation_by_telegram_username"] = telegram_username

    save_registry(registry)

    return (
        "PAPER_CONFIRMED",
        proposal,
        "Paper confirmation recorded. No broker order was submitted.",
    )

@_locked
def save_paper_preflight_result(
    proposal_id: str,
    preflight: dict,
) -> tuple[str, Optional[dict]]:
    registry = load_registry()
    proposal = registry["proposals"].get(proposal_id)

    if proposal is None:
        return "NOT_FOUND", None

    proposal["paper_preflight_status"] = (
        "PASSED" if preflight.get("passed") else "BLOCKED"
    )
    proposal["paper_preflight_at_utc"] = utc_now_iso()
    proposal["paper_preflight_result"] = preflight

    save_registry(registry)
    return "SAVED", proposal 

@_locked
def cancel_approved_proposal(
    proposal_id: str,
    telegram_user_id: Optional[int],
    telegram_username: Optional[str],
) -> tuple[str, Optional[dict], str]:
    registry = load_registry()
    changed = bool(expire_pending_proposals(registry))
    proposal = registry["proposals"].get(proposal_id)

    if proposal is None:
        if changed:
            save_registry(registry)
        return "NOT_FOUND", None, "Proposal was not found."

    if proposal.get("status") == "CANCELED":
        if changed:
            save_registry(registry)
        return "ALREADY_CANCELED", proposal, "Approval was already canceled."

    if proposal.get("status") != "APPROVED":
        if changed:
            save_registry(registry)
        return (
            "NOT_APPROVED",
            proposal,
            f"Only APPROVED proposals can be canceled; current status is {proposal.get('status')}.",
        )

    if proposal.get("execution_status") not in {
        "NOT_SUBMITTED",
        "PAPER_CONFIRMATION_RECORDED",
        "PAPER_ORDER_SESSION_NOT_FOUND",
    }:
        if changed:
            save_registry(registry)
        return (
            "HAS_BROKER_ORDER",
            proposal,
            "A broker order exists. Delete it in TWS/Gateway, then use /clearstaged.",
        )

    proposal["status"] = "CANCELED"
    proposal["canceled_at_utc"] = utc_now_iso()
    proposal["canceled_by_telegram_user_id"] = telegram_user_id
    proposal["canceled_by_telegram_username"] = telegram_username
    proposal["execution_status"] = "NOT_SUBMITTED"

    save_registry(registry)

    return (
        "CANCELED",
        proposal,
        "Approval canceled. Risk capacity released. No order was submitted.",
    )
