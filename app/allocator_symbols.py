"""Portfolio settings helpers (no broker imports, so any module can use them)."""

DEFAULTS = {
    "idle_cash": "none",         # none | tbills
    "core_spy_pct": 0.0,         # % of equity kept in core_symbol
    "core_symbol": "VOO",
    "cash_symbol": "BIL",
    "cash_buffer_pct": 3.0,      # cash kept uninvested, % of equity
    "rebalance_band_pct": 2.0,   # rebalance the core only when this far from target
}


def portfolio_cfg(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("portfolio") or {})}


def portfolio_symbols(cfg: dict) -> set:
    """Holdings managed by the allocator, not by the trading strategy."""
    pf = portfolio_cfg(cfg)
    syms = set()
    if float(pf["core_spy_pct"]) > 0:
        syms.add(pf["core_symbol"].upper())
    if pf["idle_cash"] == "tbills":
        syms.add(pf["cash_symbol"].upper())
    return syms
