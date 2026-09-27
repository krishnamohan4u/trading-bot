import csv
import math
import os
import threading
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from ibapi.client import EClient
from ibapi.contract import Contract
from ibapi.wrapper import EWrapper
from loguru import logger

load_dotenv()

HOST = os.getenv("IB_HOST", "127.0.0.1")
PORT = int(os.getenv("IB_PORT", "4002"))
CLIENT_ID = int(os.getenv("IB_CLIENT_ID", "102"))
WATCHLIST = [s.strip().upper() for s in os.getenv("WATCHLIST", "").split(",") if s.strip()]
BAR_SIZE = os.getenv("BAR_SIZE", "15 mins")
LOOKBACK = os.getenv("LOOKBACK_DURATION", "10 D")
USE_RTH = os.getenv("USE_REGULAR_TRADING_HOURS", "true").lower() == "true"
KILL_SWITCH = Path(os.getenv("KILL_SWITCH_FILE", "STOP"))

RISK_PER_TRADE = float(os.getenv("RISK_PER_TRADE", "25"))
MAX_POSITION_NOTIONAL = float(os.getenv("MAX_POSITION_NOTIONAL", "500"))
MIN_RISK_REWARD = float(os.getenv("MIN_RISK_REWARD", "2.0"))
MAX_STOP_DISTANCE_PCT = float(os.getenv("MAX_STOP_DISTANCE_PCT", "0.05"))

DATA_DIR = Path("data")
JOURNAL_PATH = DATA_DIR / "decision_journal.csv"
JOURNAL_FIELDS = [
    "scan_timestamp",
    "symbol",
    "status",
    "reason",
    "entry",
    "stop",
    "target",
    "shares",
    "notional",
    "risk_per_share",
    "planned_risk",
    "reward_risk",
    "volume",
    "avg_volume",
    "action",
]

Path("logs").mkdir(exist_ok=True)
DATA_DIR.mkdir(exist_ok=True)

logger.remove()
logger.add("logs/analyzer_{time:YYYY-MM-DD}.log", rotation="00:00", retention="30 days")
logger.add(lambda msg: print(msg, end=""))


def stock(symbol):
    contract = Contract()
    contract.symbol = symbol
    contract.secType = "STK"
    contract.exchange = "SMART"
    contract.currency = "USD"
    return contract


class Analyzer(EWrapper, EClient):
    def __init__(self):
        EClient.__init__(self, self)
        self.ready = threading.Event()
        self.done = threading.Event()
        self.bars = []
        self.req_id = 1
        self.failed = False

    def nextValidId(self, orderId):
        self.ready.set()

    def error(self, reqId, errorCode, errorString, advancedOrderRejectJson=""):
        informational = {2104, 2106, 2107, 2108, 2158}
        if errorCode not in informational:
            logger.warning(f"IBKR [{errorCode}] request={reqId}: {errorString}")
            if reqId >= 0 and errorCode >= 200:
                self.failed = True
                self.done.set()

    def historicalData(self, reqId, bar):
        self.bars.append(
            {
                "date": bar.date,
                "open": float(bar.open),
                "high": float(bar.high),
                "low": float(bar.low),
                "close": float(bar.close),
                "volume": float(bar.volume),
            }
        )

    def historicalDataEnd(self, reqId, start, end):
        self.done.set()

    def fetch(self, symbol):
        self.bars = []
        self.failed = False
        self.done.clear()
        request_id = self.req_id
        self.req_id += 1

        self.reqHistoricalData(
            request_id,
            stock(symbol),
            "",
            LOOKBACK,
            BAR_SIZE,
            "TRADES",
            1 if USE_RTH else 0,
            1,
            False,
            [],
        )

        if not self.done.wait(30):
            logger.error(f"{symbol}: timed out waiting for historical bars.")
            self.cancelHistoricalData(request_id)
            return None

        if self.failed or not self.bars:
            logger.error(f"{symbol}: no usable historical data received.")
            return None

        df = pd.DataFrame(self.bars)
        numeric = ["open", "high", "low", "close", "volume"]
        df[numeric] = df[numeric].apply(pd.to_numeric, errors="coerce")
        df = df.dropna(subset=numeric).reset_index(drop=True)

        if len(df) < 55:
            logger.warning(f"{symbol}: received {len(df)} bars; need at least 55.")
            return None
        return df


def rejected(symbol, reason, **values):
    return {
        "symbol": symbol,
        "status": "REJECTED",
        "reason": reason,
        "action": "LOG_ONLY",
        **values,
    }


def evaluate(symbol, df):
    df = df.copy()
    df["ma20"] = df["close"].rolling(20).mean()
    df["ma50"] = df["close"].rolling(50).mean()
    df["vol20"] = df["volume"].rolling(20).mean()

    # The newest bar can be incomplete, so only evaluate completed bars.
    completed = df.iloc[:-1].copy()
    if len(completed) < 54:
        return rejected(symbol, "insufficient completed bars")

    last = completed.iloc[-1]
    previous = completed.iloc[-2]
    pullback_window = completed.iloc[-6:-1]

    entry = float(last["close"])
    ma20 = float(last["ma20"])
    ma50 = float(last["ma50"])
    volume = float(last["volume"])
    avg_volume = float(last["vol20"])

    if any(np.isnan(v) for v in [ma20, ma50, avg_volume]):
        return rejected(symbol, "indicator data unavailable")

    common = {
        "entry": entry,
        "volume": volume,
        "avg_volume": avg_volume,
    }

    if not (entry > ma50 and ma20 > ma50):
        return rejected(symbol, "trend filter failed", **common)

    pullback = bool((pullback_window["low"] <= pullback_window["ma20"]).any())
    recovery = bool(previous["close"] <= previous["ma20"] and last["close"] > last["ma20"])
    if not (pullback and recovery):
        return rejected(symbol, "no pullback-and-recovery confirmation", **common)

    if volume <= avg_volume:
        return rejected(symbol, "volume is not above 20-bar average", **common)

    stop = float(completed.iloc[-5:]["low"].min())
    risk_per_share = entry - stop
    stop_distance_pct = risk_per_share / entry if entry else math.inf

    if risk_per_share <= 0:
        return rejected(symbol, "invalid stop level", **common)

    if stop_distance_pct > MAX_STOP_DISTANCE_PCT:
        return rejected(
            symbol,
            f"stop distance {stop_distance_pct:.2%} exceeds limit {MAX_STOP_DISTANCE_PCT:.2%}",
            stop=stop,
            **common,
        )

    target = entry + MIN_RISK_REWARD * risk_per_share
    reward_risk = (target - entry) / risk_per_share

    risk_sized_shares = math.floor(RISK_PER_TRADE / risk_per_share)
    notional_capped_shares = math.floor(MAX_POSITION_NOTIONAL / entry)
    shares = min(risk_sized_shares, notional_capped_shares)

    if shares < 1:
        return rejected(
            symbol,
            "risk/notional limits permit fewer than one share",
            stop=stop,
            risk_per_share=risk_per_share,
            **common,
        )

    return {
        "symbol": symbol,
        "status": "ENTRY_CANDIDATE",
        "reason": "trend, pullback, recovery, and volume checks passed",
        "entry": entry,
        "stop": stop,
        "target": target,
        "shares": shares,
        "notional": shares * entry,
        "risk_per_share": risk_per_share,
        "planned_risk": shares * risk_per_share,
        "reward_risk": reward_risk,
        "volume": volume,
        "avg_volume": avg_volume,
        "action": "LOG_ONLY",
    }


def journal(result, timestamp):
    row = {field: "" for field in JOURNAL_FIELDS}
    row["scan_timestamp"] = timestamp.isoformat()
    row["symbol"] = result.get("symbol", "")
    row["status"] = result.get("status", "")
    row["reason"] = result.get("reason", "")
    row["action"] = result.get("action", "LOG_ONLY")

    for field in JOURNAL_FIELDS:
        if field in result:
            row[field] = result[field]

    new_file = not JOURNAL_PATH.exists()
    with JOURNAL_PATH.open("a", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=JOURNAL_FIELDS)
        if new_file:
            writer.writeheader()
        writer.writerow(row)


def format_result(result):
    if result["status"] != "ENTRY_CANDIDATE":
        entry = result.get("entry")
        suffix = f" | entry={entry:.2f}" if isinstance(entry, (int, float)) else ""
        return (
            f"{result['symbol']} | REJECTED | reason={result['reason']}"
            f"{suffix} | ACTION=LOG_ONLY"
        )

    return (
        f"{result['symbol']} | ENTRY_CANDIDATE | entry={result['entry']:.2f} | "
        f"stop={result['stop']:.2f} | target={result['target']:.2f} | "
        f"shares={result['shares']} | notional=${result['notional']:.2f} | "
        f"planned_risk=${result['planned_risk']:.2f} | "
        f"R:R={result['reward_risk']:.2f} | ACTION=LOG_ONLY"
    )


def main():
    if KILL_SWITCH.exists():
        logger.error(f"Kill switch present: {KILL_SWITCH}. No analysis performed.")
        return

    if not WATCHLIST:
        logger.error("WATCHLIST is empty. Add symbols to .env.")
        return

    app = Analyzer()
    app.connect(HOST, PORT, clientId=CLIENT_ID)
    threading.Thread(target=app.run, daemon=True).start()

    if not app.ready.wait(10):
        logger.error("Could not connect to IB Gateway.")
        app.disconnect()
        return

    logger.info(
        f"Connected | mode=paper | submission=false | risk_per_trade=${RISK_PER_TRADE:.2f} | "
        f"max_notional=${MAX_POSITION_NOTIONAL:.2f} | watchlist={','.join(WATCHLIST)}"
    )

    for symbol in WATCHLIST:
        if KILL_SWITCH.exists():
            logger.warning("Kill switch appeared. Stopping safely.")
            break

        df = app.fetch(symbol)
        if df is None:
            continue

        result = evaluate(symbol, df)
        timestamp = datetime.now().astimezone()
        journal(result, timestamp)
        logger.info(f"{timestamp.strftime('%Y-%m-%d %H:%M:%S %Z')} | {format_result(result)}")

    app.disconnect()
    logger.info(f"Disconnected. No orders were submitted. Journal: {JOURNAL_PATH}")


if __name__ == "__main__":
    main()
