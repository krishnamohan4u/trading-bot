"""Ticker spelling: the bot and Yahoo write share classes with a dash (BRK-B),
IBKR with a space (BRK B). Convert at the IBKR boundary only."""


def to_ib(symbol: str) -> str:
    return symbol.strip().upper().replace("-", " ")


def from_ib(symbol: str) -> str:
    return (symbol or "").strip().upper().replace(" ", "-")
