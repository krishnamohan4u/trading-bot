from __future__ import annotations

import csv
import math
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path

from ibapi.client import EClient
from ibapi.contract import Contract
from ibapi.wrapper import EWrapper


HOST = "127.0.0.1"
PORT = 4002
CLIENT_ID = 102

SYMBOL = "SPY"
CURRENCY = "USD"

MIN_DTE = 21
MAX_DTE = 45
TARGET_DTE = 30

MAX_STRIKE_DISTANCE_PCT = 0.10
MAX_STRIKES = 5
RIGHTS = ("C", "P")

MARKET_DATA_DELAYED = 3
MARKET_DATA_DELAYED_FROZEN = 4

QUOTE_TIMEOUT_SECONDS = 45
CONTRACT_TIMEOUT_SECONDS = 10
REQUEST_PAUSE_SECONDS = 0.25

OUTPUT_DIR = Path("data")

REQUEST_ID_STOCK = 1001
REQUEST_ID_CHAIN = 1002
REQUEST_ID_QUOTE = 1003
REQUEST_ID_OPTION_START = 2000


def make_stock_contract(symbol: str) -> Contract:
    contract = Contract()
    contract.symbol = symbol
    contract.secType = "STK"
    contract.exchange = "SMART"
    contract.currency = CURRENCY
    return contract


def make_option_contract(
    symbol: str,
    expiry: str,
    strike: float,
    right: str,
    trading_class: str,
) -> Contract:
    contract = Contract()
    contract.symbol = symbol
    contract.secType = "OPT"
    contract.exchange = "SMART"
    contract.currency = CURRENCY
    contract.lastTradeDateOrContractMonth = expiry
    contract.strike = strike
    contract.right = right
    contract.multiplier = "100"
    contract.tradingClass = trading_class
    return contract


def choose_expiration(
    expirations: set[str],
    today: date | None = None,
) -> tuple[str, int] | None:
    today = today or date.today()
    candidates: list[tuple[str, int]] = []

    for expiry in expirations:
        try:
            expiry_date = datetime.strptime(expiry, "%Y%m%d").date()
        except ValueError:
            continue

        dte = (expiry_date - today).days

        if MIN_DTE <= dte <= MAX_DTE:
            candidates.append((expiry, dte))

    if not candidates:
        return None

    return min(candidates, key=lambda item: abs(item[1] - TARGET_DTE))


def choose_strikes(strikes: set[float], underlying_price: float) -> list[float]:
    lower = underlying_price * (1 - MAX_STRIKE_DISTANCE_PCT)
    upper = underlying_price * (1 + MAX_STRIKE_DISTANCE_PCT)

    in_range = sorted(
        strike
        for strike in strikes
        if lower <= strike <= upper
    )

    nearest = sorted(
        in_range,
        key=lambda strike: abs(strike - underlying_price),
    )

    return sorted(nearest[:MAX_STRIKES])


def select_chain(chains: list[dict]) -> dict | None:
    valid = [
        chain
        for chain in chains
        if chain["multiplier"] == "100"
        and chain["expirations"]
        and chain["strikes"]
    ]

    if not valid:
        return None

    smart_standard_chain = next(
        (
            chain
            for chain in valid
            if chain["exchange"] == "SMART"
            and chain["trading_class"] == SYMBOL
        ),
        None,
    )

    if smart_standard_chain is not None:
        return smart_standard_chain

    standard_class_chain = next(
        (chain for chain in valid if chain["trading_class"] == SYMBOL),
        None,
    )

    return standard_class_chain or valid[0]


def valid_price(value: float | None) -> bool:
    return (
        value is not None
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and value > 0
    )


def select_reference_price(
    last_price: float | None,
    bid_price: float | None,
    ask_price: float | None,
    close_price: float | None,
) -> tuple[float, str]:
    if valid_price(last_price):
        return float(last_price), "delayed_last"

    if valid_price(bid_price) and valid_price(ask_price):
        if bid_price <= ask_price:
            return (bid_price + ask_price) / 2, "delayed_bid_ask_midpoint"

    if valid_price(close_price):
        return float(close_price), "delayed_close"

    raise RuntimeError(
        "No usable delayed price was received. "
        "The script will not generate candidates without a valid quote."
    )


def write_candidates(
    symbol: str,
    underlying_price: float,
    quote_source: str,
    quote_timestamp_utc: str,
    expiry: str,
    dte: int,
    strikes: list[float],
    trading_class: str,
) -> Path:
    OUTPUT_DIR.mkdir(exist_ok=True)
    output_path = OUTPUT_DIR / f"{symbol.lower()}_option_candidates.csv"

    fields = [
        "symbol",
        "underlying_price",
        "quote_source",
        "quote_timestamp_utc",
        "market_data_type",
        "expiry",
        "dte",
        "strike",
        "right",
        "trading_class",
        "exchange",
        "currency",
        "multiplier",
    ]

    with output_path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()

        for right in RIGHTS:
            for strike in strikes:
                writer.writerow(
                    {
                        "symbol": symbol,
                        "underlying_price": f"{underlying_price:.2f}",
                        "quote_source": quote_source,
                        "quote_timestamp_utc": quote_timestamp_utc,
                        "market_data_type": "delayed",
                        "expiry": expiry,
                        "dte": dte,
                        "strike": f"{strike:.2f}",
                        "right": right,
                        "trading_class": trading_class,
                        "exchange": "SMART",
                        "currency": CURRENCY,
                        "multiplier": "100",
                    }
                )

    return output_path


def write_qualified_contracts(contracts: list[dict]) -> Path:
    OUTPUT_DIR.mkdir(exist_ok=True)
    output_path = OUTPUT_DIR / f"{SYMBOL.lower()}_qualified_options.csv"

    fields = [
        "symbol",
        "expiry",
        "strike",
        "right",
        "con_id",
        "local_symbol",
        "trading_class",
        "exchange",
        "primary_exchange",
        "currency",
        "multiplier",
        "min_tick",
        "valid_exchanges",
        "long_name",
        "qualified_timestamp_utc",
    ]

    with output_path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(contracts)

    return output_path


class OptionChainApp(EWrapper, EClient):
    def __init__(self) -> None:
        EClient.__init__(self, self)

        self.connected_event = threading.Event()
        self.stock_details_event = threading.Event()
        self.chain_event = threading.Event()
        self.quote_event = threading.Event()

        self.option_detail_events: dict[int, threading.Event] = {}
        self.option_detail_results: dict[int, list] = {}

        self.stock_con_id: int | None = None
        self.stock_contract: Contract | None = None
        self.chain_data: list[dict] = []

        self.delayed_bid: float | None = None
        self.delayed_ask: float | None = None
        self.delayed_last: float | None = None
        self.delayed_close: float | None = None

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

    def contractDetails(self, reqId: int, contractDetails) -> None:
        if reqId == REQUEST_ID_STOCK:
            self.stock_con_id = contractDetails.contract.conId
            self.stock_contract = contractDetails.contract
            print(
                f"Qualified underlying: {contractDetails.contract.symbol} "
                f"(conId={self.stock_con_id})"
            )
            return

        if reqId in self.option_detail_results:
            self.option_detail_results[reqId].append(contractDetails)

    def contractDetailsEnd(self, reqId: int) -> None:
        if reqId == REQUEST_ID_STOCK:
            self.stock_details_event.set()
            return

        event = self.option_detail_events.get(reqId)
        if event is not None:
            event.set()

    def securityDefinitionOptionParameter(
        self,
        reqId: int,
        exchange: str,
        underlyingConId: int,
        tradingClass: str,
        multiplier: str,
        expirations: set[str],
        strikes: set[float],
    ) -> None:
        if reqId != REQUEST_ID_CHAIN:
            return

        self.chain_data.append(
            {
                "exchange": exchange,
                "underlying_con_id": underlyingConId,
                "trading_class": tradingClass,
                "multiplier": multiplier,
                "expirations": expirations,
                "strikes": strikes,
            }
        )

    def securityDefinitionOptionParameterEnd(self, reqId: int) -> None:
        if reqId == REQUEST_ID_CHAIN:
            self.chain_event.set()

    def tickPrice(self, reqId: int, tickType: int, price: float, attrib) -> None:
        if reqId != REQUEST_ID_QUOTE or not valid_price(price):
            return

        tick_names = {
            1: "bid",
            2: "ask",
            4: "last",
            9: "close",
            66: "delayed_bid",
            67: "delayed_ask",
            68: "delayed_last",
            75: "delayed_close",
        }

        tick_name = tick_names.get(tickType, f"unknown_{tickType}")
        print(f"Quote tick: {tick_name} = {price:.2f}")

        if tickType in (4, 68):
            self.delayed_last = price
            self.quote_event.set()

        elif tickType in (1, 66):
            self.delayed_bid = price

        elif tickType in (2, 67):
            self.delayed_ask = price

        elif tickType in (9, 75):
            self.delayed_close = price
            self.quote_event.set()

        if valid_price(self.delayed_bid) and valid_price(self.delayed_ask):
            self.quote_event.set()

    def request_stock_contract(self, symbol: str) -> None:
        self.reqContractDetails(REQUEST_ID_STOCK, make_stock_contract(symbol))

    def request_option_chain(self, symbol: str, con_id: int) -> None:
        self.reqSecDefOptParams(
            REQUEST_ID_CHAIN,
            symbol,
            "",
            "STK",
            con_id,
        )

    def request_delayed_quote(self, market_data_type: int) -> None:
        if self.stock_contract is None:
            raise RuntimeError("Cannot request a quote before qualifying the stock.")

        self.reqMarketDataType(market_data_type)
        self.reqMktData(
            REQUEST_ID_QUOTE,
            self.stock_contract,
            "",
            False,
            False,
            [],
        )

    def qualify_option(self, request_id: int, contract: Contract) -> list:
        event = threading.Event()
        self.option_detail_events[request_id] = event
        self.option_detail_results[request_id] = []

        self.reqContractDetails(request_id, contract)

        if not event.wait(timeout=CONTRACT_TIMEOUT_SECONDS):
            raise TimeoutError(
                f"Timed out qualifying {contract.symbol} "
                f"{contract.lastTradeDateOrContractMonth} "
                f"{contract.right}{contract.strike}."
            )

        return self.option_detail_results[request_id]


def option_detail_to_row(contract_details) -> dict:
    contract = contract_details.contract

    return {
        "symbol": contract.symbol,
        "expiry": contract.lastTradeDateOrContractMonth,
        "strike": f"{contract.strike:.2f}",
        "right": contract.right,
        "con_id": contract.conId,
        "local_symbol": contract.localSymbol,
        "trading_class": contract.tradingClass,
        "exchange": contract.exchange,
        "primary_exchange": contract.primaryExchange,
        "currency": contract.currency,
        "multiplier": contract.multiplier,
        "min_tick": contract_details.minTick,
        "valid_exchanges": contract_details.validExchanges,
        "long_name": contract_details.longName,
        "qualified_timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }


def main() -> None:
    app = OptionChainApp()
    thread = threading.Thread(target=app.run, daemon=True)

    app.connect(HOST, PORT, clientId=CLIENT_ID)
    thread.start()

    try:
        if not app.connected_event.wait(timeout=10):
            raise TimeoutError("Timed out waiting for IBKR API connection.")

        print(f"Connected to IB Gateway. Requesting contract and chain data for {SYMBOL}.")

        app.request_stock_contract(SYMBOL)

        if not app.stock_details_event.wait(timeout=15):
            raise TimeoutError("Timed out qualifying the underlying stock contract.")

        if app.stock_con_id is None:
            raise RuntimeError("Could not determine the underlying contract ID.")

        app.request_delayed_quote(MARKET_DATA_DELAYED)

        if not app.quote_event.wait(timeout=QUOTE_TIMEOUT_SECONDS):
            print(
                f"No delayed streaming quote after {QUOTE_TIMEOUT_SECONDS} seconds. "
                "Trying delayed-frozen data."
            )

            app.cancelMktData(REQUEST_ID_QUOTE)
            app.quote_event.clear()

            app.request_delayed_quote(MARKET_DATA_DELAYED_FROZEN)

            if not app.quote_event.wait(timeout=QUOTE_TIMEOUT_SECONDS):
                raise TimeoutError(
                    f"Timed out waiting for delayed or delayed-frozen {SYMBOL} quote data."
                )

        underlying_price, quote_source = select_reference_price(
            last_price=app.delayed_last,
            bid_price=app.delayed_bid,
            ask_price=app.delayed_ask,
            close_price=app.delayed_close,
        )

        quote_timestamp_utc = datetime.now(timezone.utc).isoformat()

        print(
            f"Reference price: {underlying_price:.2f} "
            f"(source={quote_source}, data=delayed)"
        )

        app.cancelMktData(REQUEST_ID_QUOTE)

        app.request_option_chain(SYMBOL, app.stock_con_id)

        if not app.chain_event.wait(timeout=20):
            raise TimeoutError("Timed out waiting for option-chain data.")

        chain = select_chain(app.chain_data)
        if chain is None:
            raise RuntimeError("No usable option chain was returned.")

        selection = choose_expiration(chain["expirations"])
        if selection is None:
            raise RuntimeError(
                f"No expiration found between {MIN_DTE} and {MAX_DTE} DTE."
            )

        expiry, dte = selection
        strikes = choose_strikes(chain["strikes"], underlying_price)

        if not strikes:
            raise RuntimeError(
                "No strikes were found inside the configured ±10% price range."
            )

        candidate_file = write_candidates(
            symbol=SYMBOL,
            underlying_price=underlying_price,
            quote_source=quote_source,
            quote_timestamp_utc=quote_timestamp_utc,
            expiry=expiry,
            dte=dte,
            strikes=strikes,
            trading_class=chain["trading_class"],
        )

        print(f"Selected chain: {chain['exchange']} / {chain['trading_class']}")
        print(f"Selected expiration: {expiry} ({dte} DTE)")
        print(f"Selected strikes: {', '.join(f'{strike:.2f}' for strike in strikes)}")
        print(f"Saved candidate metadata: {candidate_file}")
        print()
        print("Qualifying candidate contracts (read-only)...")

        qualified_rows: list[dict] = []
        request_id = REQUEST_ID_OPTION_START

        for right in RIGHTS:
            for strike in strikes:
                option = make_option_contract(
                    symbol=SYMBOL,
                    expiry=expiry,
                    strike=strike,
                    right=right,
                    trading_class=chain["trading_class"],
                )

                matches = app.qualify_option(request_id, option)

                if len(matches) == 1:
                    row = option_detail_to_row(matches[0])
                    qualified_rows.append(row)

                    print(
                        f"  Qualified {right} {strike:.2f}: "
                        f"conId={row['con_id']} | "
                        f"localSymbol={row['local_symbol']} | "
                        f"minTick={row['min_tick']}"
                    )

                elif len(matches) == 0:
                    print(f"  Rejected {right} {strike:.2f}: no matching contract.")

                else:
                    print(
                        f"  Rejected {right} {strike:.2f}: "
                        f"{len(matches)} ambiguous contract matches."
                    )

                request_id += 1
                time.sleep(REQUEST_PAUSE_SECONDS)

        if not qualified_rows:
            raise RuntimeError("No option candidates were uniquely qualified.")

        qualified_file = write_qualified_contracts(qualified_rows)

        print()
        print(f"Uniquely qualified contracts: {len(qualified_rows)}")
        print(f"Saved qualified contracts: {qualified_file}")
        print("Order placement: disabled (read-only contract qualification).")

    finally:
        if app.isConnected():
            app.disconnect()

        time.sleep(1)
        print("Disconnected.")


if __name__ == "__main__":
    main()