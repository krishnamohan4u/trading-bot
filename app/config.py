import os
from pathlib import Path
import yaml
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.yaml"
ENV_PATH = BASE_DIR / ".env"

load_dotenv(ENV_PATH)

def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    # Merge Telegram secrets from .env if not set in config
    if not cfg.get("telegram"):
        cfg["telegram"] = {}
    cfg["telegram"]["bot_token"] = (
        cfg["telegram"].get("bot_token") or os.getenv("TELEGRAM_BOT_TOKEN", "")
    )
    cfg["telegram"]["chat_id"] = (
        cfg["telegram"].get("chat_id") or os.getenv("TELEGRAM_CHAT_ID", "")
    )

    # IB overrides from env (optional)
    if not cfg.get("broker"):
        cfg["broker"] = {}
    cfg["broker"]["host"] = os.getenv("IB_HOST", cfg["broker"].get("host", "127.0.0.1"))
    cfg["broker"]["port"] = int(os.getenv("IB_PORT", cfg["broker"].get("port", 4002)))
    cfg["broker"]["client_id"] = int(
        os.getenv("IB_CLIENT_ID", cfg["broker"].get("client_id", 1))
    )

    return cfg
