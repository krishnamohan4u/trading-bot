import csv
import os
import threading
from datetime import date, datetime
from pathlib import Path

from dotenv import load_dotenv
from ibapi.client import EClient
from ibapi.contract import Contract
from ibapi.wrapper import EWrapper
from loguru import logger

load_dotenv()

HOST = os.getenv("IB_HOST", "127.0.0.1")
PORT = int(os.getenv("IB_PORT", "4002"))
CLIENT_ID = int(os.getenv("IB_CLIENT_ID", "103"))
UNDERLYINGS = [
    item.strip().upper()
    for item in os.getenv("OPTIONS_UNDERLYINGS", "").split(",")
    if item.strip()
]
MIN_DTE = int(os.getenv("OPTIONS_MIN_DTE", "21"))
MAX_DTE = int(os.getenv("OPTIONS_MAX_DTE", "45"))
KILL_SWITCH = Path(os.getenv("KILL_SWITCH_FILE", "STOP"))

DATA_DIR = Path("data")
OUTPUT_PATH = DATA_DIR / "option_chain_expiries.csv"
FIELDS = [
    "scan_timestamp",
    "symbol",
    "con_id",
    "exchange",
    "trading_class",
    "multiplier",
    "expiration",
    "dte",
    "strike_count",
    "lowest_strike",
    "highest_strike",
    "action",
]

DATA_DIR.mkdir(exist_ok=True)
Path("logs").mkdir(exist_ok=True)

logger.remove()
logger.add("logs/options_chain_{time:YYYY-MM-DD}.log", rotation="00:00", retention="30 days")
logger.add(lambda message: print(message, end=""))


def stock_contract(symbol):
    contract = Contract()
    contract.symbol = symbol
    contract.secType = "STK"
    contract.exchange = "SMART"
    contract.currency = "USD"
    return contract


class OptionChainDiscovery(EWrapper, EClient):
    def __init__(self):
        EClient.__init__(self, self)
        self.connected = threading.Event()
        self.next_req_id = 1
        self.contract_events = {}
        self.contract_results = {}
        self.chain_events = {}
        self.chain_results = {}

    def nextValidId(self, orderId):
        self.connected.set()

    def error(self, reqId, errorCode, errorString, advancedOrderRejectJson=""):
        informational = {2104, 2106, 2107, 2108, 2158}
        if errorCode not in informational:
            logger.warning(f"IBKR [{errorCode}] request={reqId}: {errorString}")

    def contractDetails(self, reqId, contractDetails):
        self.contract_results.setdefault(reqId, []).append(contractDetails)

    def contractDetailsEnd(self, reqId):
        event = self.contract_events.get(reqId)
        if event:
            event.set()

    def securityDefinitionOptionParameter(
        self,
        reqId,
        exchange,
        underlyingConId,
        tradingClass,
        multiplier,
        expirations,
        strikes,
    ):
        self.chain_results.setdefault(reqId, []).append(
            {
                "exchange": exchange,
                "underlying_con_id": underlyingConId,
                "trading_class": tradingClass,
                "multiplier": str(multiplier),
                "expirations": sorted(expirations),
                "strikes": sorted(strikes),
            }
        )

    def securityDefinitionOptionParameterEnd(self, reqId):
        event = self.chain_events.get(reqId)
        if event:
            event.set()

    def new_request_id(self):
        req_id = self.next_req_id
        self.next_req_id += 1
        return req_id

    def resolve_underlying(self, symbol):
        req_id = self.new_request_id()
        event = threading.Event()
        self.contract_events[req_id] = event
        self.contract_results[req_id] = []

        self.reqContractDetails(req_id, stock_contract(symbol))

        if not event.wait(30):
            logger.error(f"{symbol}: timed out resolving stock contract.")
            return None

        results = self.contract_results.pop(req_id, [])
        self.contract_events.pop(req_id, None)

        if not results:
            logger.error(f"{symbol}: no stock contract details returned.")
            return None

        return results[0].contract

    def discover_chain(self, symbol, contract):
        req_id = self.new_request_id()
        event = threading.Event()
        self.chain_events[req_id] = event
        self.chain_results[req_id] = []

        self.reqSecDefOptParams(
            req_id,
            symbol,
            "",
            contract.secType,
            contract.conId,
        )

        if not event.wait(45):
            logger.error(f"{symbol}: timed out retrieving option-chain parameters.")
            return []

        results = self.chain_results.pop(req_id, [])
        self.chain_events.pop(req_id, None)
        return results


def parse_expiry(expiry):
    return datetime.strptime(expiry, "%Y%m%d").date()


def write_rows(rows):
    new_file = not OUTPUT_PATH.exists()
    with OUTPUT_PATH.open("a", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=FIELDS)
        if new_file:
            writer.writeheader()
        writer.writerows(rows)


def main():
    if KILL_SWITCH.exists():
        logger.error(f"Kill switch present: {KILL_SWITCH}. No options analysis performed.")
        return

    if not UNDERLYINGS:
        logger.error("OPTIONS_UNDERLYINGS is empty in .env.")
        return

    app = OptionChainDiscovery()
    app.connect(HOST, PORT, clientId=CLIENT_ID)
    threading.Thread(target=app.run, daemon=True).start()

    if not app.connected.wait(10):
        logger.error("Could not connect to IB Gateway.")
        app.disconnect()
        return

    logger.info(
        f"Connected | options_mode=analysis_only | "
        f"dte_window={MIN_DTE}-{MAX_DTE} | underlyings={','.join(UNDERLYINGS)}"
    )

    scan_timestamp = datetime.now().astimezone()
    output_rows = []

    for symbol in UNDERLYINGS:
        if KILL_SWITCH.exists():
            logger.warning("Kill switch appeared. Stopping safely.")
            break

        contract = app.resolve_underlying(symbol)
        if not contract:
            continue

        chains = app.discover_chain(symbol, contract)
        if not chains:
            logger.warning(f"{symbol}: no option-chain parameters returned.")
            continue

        matching_expiries = 0
        for chain in chains:
            if chain["multiplier"] != "100" or not chain["strikes"]:
                continue

            valid_expiries = []
            for expiry in chain["expirations"]:
                try:
                    expiry_date = parse_expiry(expiry)
                except ValueError:
                    continue

                dte = (expiry_date - date.today()).days
                if MIN_DTE <= dte <= MAX_DTE:
                    valid_expiries.append((expiry, dte))

            if not valid_expiries:
                continue

            strike_values = [float(value) for value in chain["strikes"]]
            for expiry, dte in valid_expiries:
                output_rows.append(
                    {
                        "scan_timestamp": scan_timestamp.isoformat(),
                        "symbol": symbol,
                        "con_id": contract.conId,
                        "exchange": chain["exchange"],
                        "trading_class": chain["trading_class"],
                        "multiplier": chain["multiplier"],
                        "expiration": expiry,
                        "dte": dte,
                        "strike_count": len(strike_values),
                        "lowest_strike": min(strike_values),
                        "highest_strike": max(strike_values),
                        "action": "CHAIN_DISCOVERY_ONLY",
                    }
                )
                matching_expiries += 1

        logger.info(
            f"{symbol}: chain responses={len(chains)} | "
            f"expiries in {MIN_DTE}-{MAX_DTE} DTE window={matching_expiries} | "
            f"ACTION=CHAIN_DISCOVERY_ONLY"
        )

    if output_rows:
        write_rows(output_rows)
        logger.info(f"Wrote {len(output_rows)} expiry rows to {OUTPUT_PATH}.")
    else:
        logger.warning("No expiry rows matched the configured DTE window.")

    app.disconnect()
    logger.info("Disconnected. No option quotes or orders were requested.")


if __name__ == "__main__":
    main()
