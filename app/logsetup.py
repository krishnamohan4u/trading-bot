import logging
import re
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

# Telegram puts the bot token in its URLs, so request errors would write it to the log.
TOKEN_PATTERN = re.compile(r"bot\d{6,}:[A-Za-z0-9_-]{20,}")


class RedactingFormatter(logging.Formatter):
    """Hides Telegram bot tokens anywhere in a log line, tracebacks included."""

    def format(self, record: logging.LogRecord) -> str:
        return TOKEN_PATTERN.sub("bot<token hidden>", super().format(record))


LOGS_DIR = Path(__file__).resolve().parent.parent / "logs"


def setup_logging(name: str) -> None:
    """Console plus logs/<name>.log, rotated at midnight and kept for 30 days."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    if getattr(root, "_bot_configured", False):
        return
    fmt = RedactingFormatter("%(asctime)s [%(levelname)s] %(threadName)s %(name)s: %(message)s")
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    file_handler = TimedRotatingFileHandler(
        LOGS_DIR / f"{name}.log", when="midnight", backupCount=30, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    root.handlers[:] = [console, file_handler]
    root.setLevel(logging.INFO)
    logging.getLogger("ib_insync").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    root._bot_configured = True
