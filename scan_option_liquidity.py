from __future__ import annotations

import csv
import math
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from ibapi.client import EClient
from ibapi.contract import Contract
from ibapi.wrapper import EWrapper


HOST = "127.0.0.1"
PORT = 4002
CLIENT_ID = 103

SYMBOL = "SPY"

MARKET_DATA_DELAYED = 3
OPTION_QUOTE_TIMEOUT_SECONDS = 20
REQUEST_PAUSE_SECONDS = 0.50

MAX_BID_ASK_SPREAD_PCT = 0.05
MIN_OPTION_VOLUME = 1_000
MIN_OPEN_INTEREST = 1_000

INPUT_DIR = Path("data")
INPUT_FILE = INPUT_DIR / f"{SYMBOL.lower()}_qualified_options.csv"
OUTPUT_FILE = INPUT_DIR / f"{SYMBOL.lower()}_option_liquidity.csv"

REQUEST_ID_OPTION_START = 3000

DELAYED_BID = 66
DELAYED_ASK = 67
DELAYED_LAST = 68
DELAYED_CLOSE = 75
DELAYED_VOLUME = 74


def valid_number(value: float | None) -> bool:
    return (
        value is not None
        and isinstance(value, (int, float))
        and math.isfinite(value)
    )


def valid_price(value: float | None) -> bool:
    return valid_number(value) and value > 0


def as_float(value: str) -> float:
    return float(value.strip())


def make_option_contract(row: dict[str, str]) -> Contract:
    contract = Contract()
    contract.conId = int(row["con_id"])
    contract.symbol = row["symbol"]
    contract.secType = "OPT"
    contract.exchange = "SMART"
    contract.currency = row["currency"]
    contract.lastTradeDateOrContractMonth = row["expiry"]
    contract.strike = as_float(row["strike"])
    contract.right = row["right"]
    contract.multiplier = row["multiplier"]
    contract.tradingClass = row["trading_class"]
    return contract


def read_qualified_options() -> list[dict[str, str]]:
    if not INPUT_FILE.exists():
        raise FileNotFoundError(
            f"Missing {INPUT_FILE}. Run discover_option_chains.py successfully first."
        )

    with INPUT_FILE.open("r", newline="", encoding="utf-8") as file:
        rows = list(csv.DictReader(file))

    if not rows:
        raise RuntimeError(f"{INPUT_FILE} contains no qualified option contracts.")

    return rows


def calculate_midpoint(bid: float | None, ask: float | None) -> float | None:
    if valid_price(bid) and valid_price(ask) and bid <= ask:
        return (bid + ask) / 2

    return None


def calculate_spread_pct(
    bid: float | None,
    ask: float | None,
    midpoint: float | None,
) -> float | None:
    if (
        valid_price(bid)
        and valid_price(ask)
        and valid_price(midpoint)
        and ask >= bid
    ):
        return (ask - bid) / midpoint

    return None


def clean_float(value: float | None, digits: int = 6) -> str:
    if not valid_number(value):
        return ""

    return f"{value:.{digits}f}"


class OptionLiquidityApp(EWrapper, EClient):
    def __init__(self) -> None:
        EClient.__init__(self, self)

        self.connected_event = threading.Event()
        self.quote_events: dict[int, threading.Event] = {}
        self.quote_data: dict[int, dict[str, float | None]] = {}

    def nextValidId(self, order_id: int) -> None:
        self.connected_event.set()

    def error(
        self,
        reqId: int,
        errorCode: int,
        errorString: str,
        advancedOrderRejectJson: str = "",
    ) -> None:
        print(f"IBKR error | request={reqId} | code={errorCode} | {errorString}")

    def tickPrice(self, reqId: int, tickType: int, price: float, attrib) -> None:
        if reqId not in self.quote_data or not valid_price(price):
            return

        data = self.quote_data[reqId]

        if tickType in (1, DELAYED_BID):
            data["bid"] = price

        elif tickType in (2, DELAYED_ASK):
            data["ask"] = price

        elif tickType in (4, DELAYED_LAST):
            data["last"] = price

        elif tickType in (9, DELAYED_CLOSE):
            data["close"] = price

        if valid_price(data["bid"]) and valid_price(data["ask"]):
            self.quote_events[reqId].set()

    def tickSize(self, reqId: int, tickType: int, size: float) -> None:
        if reqId not in self.quote_data or not valid_number(size) or size < 0:
            return

        data = self.quote_data[reqId]

        if tickType in (8, DELAYED_VOLUME):
            data["volume"] = size

    def tickGeneric(self, reqId: int, tickType: int, value: float) -> None:
        if reqId not in self.quote_data or not valid_number(value):
            return

        data = self.quote_data[reqId]

        if tickType == 27:
            data["open_interest"] = value

    def tickOptionComputation(
        self,
        reqId: int,
        tickType: int,
        tickAttrib,
        impliedVol: float,
        delta: float,
        optPrice: float,
        pvDividend: float,
        gamma: float,
        vega: float,
        theta: float,
        undPrice: float,
    ) -> None:
        if reqId not in self.quote_data:
            return

        data = self.quote_data[reqId]

        if valid_number(impliedVol) and impliedVol >= 0:
            data["implied_volatility"] = impliedVol

        if valid_number(delta):
            data["delta"] = delta

        if valid_number(gamma):
            data["gamma"] = gamma

        if valid_number(vega):
            data["vega"] = vega

        if valid_number(theta):
            data["theta"] = theta

        if valid_price(optPrice):
            data["model_option_price"] = optPrice

        if valid_price(undPrice):
            data["model_underlying_price"] = undPrice

    def request_option_quote(
        self,
        request_id: int,
        contract: Contract,
    ) -> dict[str, float | None]:
        self.quote_events[request_id] = threading.Event()
        self.quote_data[request_id] = {
            "bid": None,
            "ask": None,
            "last": None,
            "close": None,
            "volume": None,
            "open_interest": None,
            "implied_volatility": None,
            "delta": None,
            "gamma": None,
            "vega": None,
            "theta": None,
            "model_option_price": None,
            "model_underlying_price": None,
        }

        self.reqMarketDataType(MARKET_DATA_DELAYED)

        self.reqMktData(
            request_id,
            contract,
            "100,101,104,106",
            False,
            False,
            [],
        )

        self.quote_events[request_id].wait(timeout=OPTION_QUOTE_TIMEOUT_SECONDS)

        self.cancelMktData(request_id)

        return self.quote_data[request_id]


def build_result_row(
    contract_row: dict[str, str],
    quote: dict[str, float | None],
) -> dict[str, str]:
    bid = quote["bid"]
    ask = quote["ask"]
    midpoint = calculate_midpoint(bid, ask)
    spread_pct = calculate_spread_pct(bid, ask, midpoint)

    has_valid_market = midpoint is not None and spread_pct is not None
    passes_spread = (
        spread_pct is not None
        and spread_pct <= MAX_BID_ASK_SPREAD_PCT
    )

    volume = quote["volume"]
    open_interest = quote["open_interest"]

    liquidity_flags: list[str] = []

    if not has_valid_market:
        liquidity_flags.append("REJECT_MISSING_OR_INVALID_BID_ASK")
    elif not passes_spread:
        liquidity_flags.append("REJECT_SPREAD_OVER_5_PCT")

    if valid_number(volume) and volume < MIN_OPTION_VOLUME:
        liquidity_flags.append("WATCH_LOW_VOLUME")

    if valid_number(open_interest) and open_interest < MIN_OPEN_INTEREST:
        liquidity_flags.append("WATCH_LOW_OPEN_INTEREST")

    if not valid_number(volume):
        liquidity_flags.append("INFO_VOLUME_UNAVAILABLE")

    if not valid_number(open_interest):
        liquidity_flags.append("INFO_OPEN_INTEREST_UNAVAILABLE")

    status = "QUALIFY_LIQUIDITY" if not any(
        flag.startswith("REJECT_") for flag in liquidity_flags
    ) else "REJECT"

    return {
        "symbol": contract_row["symbol"],
        "expiry": contract_row["expiry"],
        "strike": contract_row["strike"],
        "right": contract_row["right"],
        "con_id": contract_row["con_id"],
        "local_symbol": contract_row["local_symbol"],
        "market_data_type": "delayed",
        "quote_timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "bid": clean_float(bid),
        "ask": clean_float(ask),
        "last": clean_float(quote["last"]),
        "close": clean_float(quote["close"]),
        "midpoint": clean_float(midpoint),
        "spread_dollars": clean_float(
            ask - bid if valid_price(bid) and valid_price(ask) else None
        ),
        "spread_pct": clean_float(spread_pct),
        "volume": clean_float(volume, digits=0),
        "open_interest": clean_float(open_interest, digits=0),
        "implied_volatility": clean_float(quote["implied_volatility"]),
        "delta": clean_float(quote["delta"]),
        "gamma": clean_float(quote["gamma"]),
        "vega": clean_float(quote["vega"]),
        "theta": clean_float(quote["theta"]),
        "model_option_price": clean_float(quote["model_option_price"]),
        "model_underlying_price": clean_float(quote["model_underlying_price"]),
        "liquidity_status": status,
        "liquidity_flags": "|".join(liquidity_flags) or "NONE",
    }


def write_results(rows: list[dict[str, str]]) -> None:
    if not rows:
        raise RuntimeError("No option-liquidity rows were generated.")

    OUTPUT_FILE.parent.mkdir(exist_ok=True)

    with OUTPUT_FILE.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    qualified_options = read_qualified_options()

    app = OptionLiquidityApp()
    thread = threading.Thread(target=app.run, daemon=True)

    app.connect(HOST, PORT, clientId=CLIENT_ID)
    thread.start()

    try:
        if not app.connected_event.wait(timeout=10):
            raise TimeoutError("Timed out waiting for IBKR API connection.")

        print(
            f"Connected to IB Gateway. Scanning {len(qualified_options)} "
            "qualified option contracts using delayed market data."
        )

        result_rows: list[dict[str, str]] = []
        request_id = REQUEST_ID_OPTION_START

        for row in qualified_options:
            contract = make_option_contract(row)

            print(
                f"Requesting {row['right']} {row['strike']} "
                f"(conId={row['con_id']})..."
            )

            quote = app.request_option_quote(request_id, contract)
            result = build_result_row(row, quote)
            result_rows.append(result)

            print(
                f"  status={result['liquidity_status']} | "
                f"bid={result['bid'] or 'N/A'} | "
                f"ask={result['ask'] or 'N/A'} | "
                f"spread_pct={result['spread_pct'] or 'N/A'} | "
                f"flags={result['liquidity_flags']}"
            )

            request_id += 1
            time.sleep(REQUEST_PAUSE_SECONDS)

        write_results(result_rows)

        qualified_count = sum(
            row["liquidity_status"] == "QUALIFY_LIQUIDITY"
            for row in result_rows
        )

        print()
        print(f"Liquidity-qualified contracts: {qualified_count}/{len(result_rows)}")
        print(f"Saved results: {OUTPUT_FILE}")
        print("Order placement: disabled (read-only liquidity scan).")

    finally:
        if app.isConnected():
            app.disconnect()

        time.sleep(1)
        print("Disconnected.")


if __name__ == "__main__":
    main()