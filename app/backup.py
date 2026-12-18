"""Daily backup of the bot's records, sent to your own Telegram chat.

If the server is lost, the proposals, decisions and settings survive: the file
sits in your Telegram chat (off the server) and the last 7 copies stay in
data/backups/. To restore, copy a backup to the server and run
`tar -xzf <file>` inside ~/trading-bot with the bot stopped.

Included: the files directly in data/ (proposals, decision journal, stats,
universe) and config.yaml. Not included: .env (secrets), price history
(data/bars, re-downloadable) and logs.
"""
import logging
import tarfile
from datetime import datetime
from pathlib import Path

import requests

logger = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parent.parent
DATA = REPO / "data"
BACKUP_DIR = DATA / "backups"
KEEP = 7
SUFFIXES = {".json", ".jsonl", ".csv", ".txt"}
MAX_TELEGRAM_BYTES = 45 * 1024 * 1024  # Telegram bots may send up to 50 MB


def backup_files() -> list[Path]:
    files = [p for p in sorted(DATA.iterdir()) if p.is_file() and p.suffix in SUFFIXES] if DATA.exists() else []
    cfg = REPO / "config.yaml"
    return files + ([cfg] if cfg.exists() else [])


def make_backup(now: datetime | None = None) -> Path:
    now = now or datetime.now()
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    path = BACKUP_DIR / f"bot-backup-{now:%Y-%m-%d-%H%M}.tgz"
    with tarfile.open(path, "w:gz") as tar:
        for f in backup_files():
            tar.add(f, arcname=str(f.relative_to(REPO)).replace("\\", "/"))
    old = sorted(BACKUP_DIR.glob("bot-backup-*.tgz"))[:-KEEP]
    for p in old:
        p.unlink(missing_ok=True)
    return path


def send_backup(bot_token: str, chat_id: str, path: Path) -> bool:
    size = path.stat().st_size
    if size > MAX_TELEGRAM_BYTES:
        logger.error("Backup %s is %d bytes: too big for Telegram.", path.name, size)
        return False
    try:
        with path.open("rb") as fh:
            r = requests.post(f"https://api.telegram.org/bot{bot_token}/sendDocument",
                              data={"chat_id": chat_id, "caption": f"Bot backup ({size / 1024:.0f} KB)",
                                    "disable_notification": True},
                              files={"document": (path.name, fh, "application/gzip")}, timeout=60)
        r.raise_for_status()
        return bool(r.json().get("ok"))
    except requests.RequestException as exc:
        logger.error("Sending the backup failed (%s).", type(exc).__name__)
        return False


def run_backup(cfg: dict) -> str:
    path = make_backup()
    token, chat = cfg["telegram"]["bot_token"], cfg["telegram"]["chat_id"]
    sent = bool(token and chat) and send_backup(token, chat, path)
    logger.info("Backup %s (%s)", path.name, "sent to Telegram" if sent else "kept on the server only")
    return f"Backup {path.name}: " + ("sent above." if sent else "saved on the server, but NOT sent to Telegram.")
