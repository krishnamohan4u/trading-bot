import json
from pathlib import Path
from datetime import datetime
from typing import Any, Dict

def append_audit_entry(logs_dir: Path, entry: Dict[str, Any]):
    today = datetime.utcnow().strftime("%Y-%m-%d")
    log_file = logs_dir / f"audit_{today}.jsonl"

    entry["timestamp_utc"] = datetime.utcnow().isoformat()

    with log_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
