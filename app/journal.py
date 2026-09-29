import csv
from pathlib import Path
from typing import Dict, Any, List
from datetime import datetime

def init_journal_file(journal_path: Path):
    if not journal_path.exists():
        with journal_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow([
                "trade_id",
                "symbol",
                "side",
                "entry_date",
                "entry_price",
                "exit_date",
                "exit_price",
                "size",
                "pnl_usd",
                "pnl_pct",
                "r_multiple",
                "strategy_version",
                "notes",
            ])

def append_trade_entry(journal_path: Path, row: Dict[str, Any]):
    init_journal_file(journal_path)
    with journal_path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=[
            "trade_id",
            "symbol",
            "side",
            "entry_date",
            "entry_price",
            "exit_date",
            "exit_price",
            "size",
            "pnl_usd",
            "pnl_pct",
            "r_multiple",
            "strategy_version",
            "notes",
        ])
        writer.writerow(row)
