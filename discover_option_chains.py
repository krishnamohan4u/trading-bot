from __future__ import annotations

import threading
import time
from datetime import date, datetime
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

OUTPUT_DIR = Path("data")

REQUEST_ID_CONTRACT = 1001
REQUEST_ID_CHAIN = 1002


def make_stock_contract(symbol: str) -> Contract:
    contract = Contract()
    contract.symbol = symbol
    contract.secType = "STK"
    contract.exchange = "SMART"
    contract.currency = CURRENCY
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


def write_candidates(
    symbol: str,
    underlying_price: float,
    expiry: str,
    dte: int,
    strikes: list[float],
    trading_class: str,
) -> Path:
    OUTPUT_DIR.mkdir(exist_ok=True)

    output_path = OUTPUT_DIR / f"{symbol.lower()}_option_candidates.csv"

    rows = [
        "symbol,underlying_price,expiry,dte,strike,right,trading_class,exchange,currency,multiplier"
    ]

    for right in RIGHTS:
        for strike in strikes:
            rows.append(
                ",".join(
                    [
                        symbol,
                        f"{underlying_price:.2f}",
                        expiry,
                        str(dte),
                        f"{strike:.2f}",
                        right,
                        trading_class,
                        "SMART",
                        CURRENCY,
                        "100",
                    ]
                )
            )

    output_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return output_path


class OptionChainApp(EWrapper, EClient):
    def __init__(self) -> None:
        EClient.__init__(self, self)

        self.connected_event = threading.Event()
        self.stock_details_event = threading.Event()
        self.chain_event = threading.Event()

        self.stock_con_id: int | None = None
        self.chain_data: list[dict] = []
        self.errors: list[str] = []

    def nextValidId(self, order_id: int) -> None:
        self.connected_event.set()

    def error(
        self,
        reqId: int,
        errorCode: int,
        errorString: str,
        advancedOrderRejectJson: str = "",
    ) -> None:
        message = f"IBKR error | request={reqId} | code={errorCode} | {errorString}"
        print(message)
        self.errors.append(message)

    def contractDetails(self, reqId: int, contractDetails) -> None:
        if reqId == REQUEST_ID_CONTRACT:
            self.stock_con_id = contractDetails.contract.conId
            print(
                f"Qualified underlying: {contractDetails.contract.symbol} "
                f"(conId={self.stock_con_id})"
            )

    def contractDetailsEnd(self, reqId: int) -> None:
        if reqId == REQUEST_ID_CONTRACT:
            self.stock_details_event.set()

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

    def request_stock_contract(self, symbol: str) -> None:
        self.reqContractDetails(REQUEST_ID_CONTRACT, make_stock_contract(symbol))

    def request_option_chain(self, symbol: str, con_id: int) -> None:
        self.reqSecDefOptParams(
            REQUEST_ID_CHAIN,
            symbol,
            "",
            "STK",
            con_id,
        )


def main() -> None:
    app = OptionChainApp()
    thread = threading.Thread(target=app.run, daemon=True)

    app.connect(HOST, PORT, clientId=CLIENT_ID)
    thread.start()

    try:
        if not app.connected_event.wait(timeout=10):
            raise TimeoutError("Timed out waiting for IBKR API connection.")

        print(f"Connected to IB Gateway. Requesting option-chain metadata for {SYMBOL}.")

        app.request_stock_contract(SYMBOL)

        if not app.stock_details_event.wait(timeout=15):
            raise TimeoutError("Timed out qualifying the underlying stock contract.")

        if app.stock_con_id is None:
            raise RuntimeError("Could not determine the underlying contract ID.")

        app.request_option_chain(SYMBOL, app.stock_con_id)

        if not app.chain_event.wait(timeout=20):
            raise TimeoutError("Timed out waiting for option-chain data.")

        print()
        print(f"IBKR returned {len(app.chain_data)} chain definition(s):")

        for item in app.chain_data:
            sample_expiries = sorted(item["expirations"])[:5]
            print(
                f"  exchange={item['exchange'] or 'N/A'} | "
                f"class={item['trading_class'] or 'N/A'} | "
                f"multiplier={item['multiplier'] or 'N/A'} | "
                f"expirations={len(item['expirations'])} | "
                f"strikes={len(item['strikes'])} | "
                f"first_expiries={sample_expiries}"
            )

        print()

        chain = select_chain(app.chain_data)
        if chain is None:
            raise RuntimeError("No usable option chain was returned.")

        selection = choose_expiration(chain["expirations"])
        if selection is None:
            available = sorted(chain["expirations"])[:20]
            raise RuntimeError(
                f"No expiration found between {MIN_DTE} and {MAX_DTE} DTE. "
                f"Sample available expirations: {available}"
            )

        expiry, dte = selection

        print(f"Selected chain exchange: {chain['exchange']}")
        print(f"Selected trading class: {chain['trading_class']}")
        print(f"Selected expiration: {expiry} ({dte} DTE)")
        print(f"Available strikes: {len(chain['strikes'])}")
        print()

        raw_price = input(f"Enter a reference price for {SYMBOL}: ").strip()
        underlying_price = float(raw_price)

        strikes = choose_strikes(chain["strikes"], underlying_price)
        if not strikes:
            raise RuntimeError(
                "No strikes were found inside the configured ±10% price range."
            )

        lower = underlying_price * (1 - MAX_STRIKE_DISTANCE_PCT)
        upper = underlying_price * (1 + MAX_STRIKE_DISTANCE_PCT)

        print()
        print(f"Reference underlying price: {underlying_price:.2f}")
        print(f"Strike window: {lower:.2f} to {upper:.2f}")
        print(f"Selected strikes: {', '.join(f'{strike:.2f}' for strike in strikes)}")
        print(f"Candidate contracts: {len(strikes) * len(RIGHTS)}")
        print("Order placement: disabled (read-only data discovery).")

        output_file = write_candidates(
            symbol=SYMBOL,
            underlying_price=underlying_price,
            expiry=expiry,
            dte=dte,
            strikes=strikes,
            trading_class=chain["trading_class"],
        )

        print(f"Saved candidate metadata: {output_file}")

    finally:
        if app.isConnected():
            app.disconnect()

        time.sleep(1)
        print("Disconnected.")


if __name__ == "__main__":
    main()