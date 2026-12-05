import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Optional

@dataclass
class Proposal:
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    symbol: str = ""
    side: str = "BUY"
    entry_price: float = 0.0
    stop_price: float = 0.0
    target_price: Optional[float] = None
    size: int = 0
    risk_pct: float = 0.0
    risk_usd: float = 0.0
    rationale: str = ""
    status: str = "PENDING"  # PENDING, APPROVED, REJECTED, FILLED, CANCELED
    created_at: str = field(default_factory=lambda: datetime.utcnow().isoformat())
    approved_at: Optional[str] = None
    rejected_at: Optional[str] = None
    paper_fill_test: bool = True
    size: int = 1

    def to_dict(self) -> dict:
        return asdict(self)
