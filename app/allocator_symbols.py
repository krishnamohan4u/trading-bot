"""Portfolio settings helpers (no broker imports, so any module can use them)."""

DEFAULTS = {
    "idle_cash": "none",         # none | tbills
    "core_spy_pct": 0.0,         # % of equity kept in core_symbol
    "core_min_pct": 0.0,         # sell core down to this % to pay for a trade; 0 = never sell it
    "core_symbol": "VOO",
    "cash_symbol": "BIL",
    "cash_buffer_pct": 3.0,      # cash kept uninvested, % of equity
    "rebalance_band_pct": 2.0,   # rebalance the core only when this far from target
}


def portfolio_cfg(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("portfolio") or {})}


def core_floor_pct(pf: dict) -> float | None:
    """Lowest core share (% of equity) that paying for trades may leave, or None when it may not be sold."""
    low, target = float(pf.get("core_min_pct") or 0), float(pf.get("core_spy_pct") or 0)
    return low if 0 < low < target else None


def portfolio_symbols(cfg: dict) -> set:
    """Holdings managed by the allocator, not by the trading strategy."""
    pf = portfolio_cfg(cfg)
    syms = set()
    if float(pf["core_spy_pct"]) > 0:
        syms.add(pf["core_symbol"].upper())
    if pf["idle_cash"] == "tbills":
        syms.add(pf["cash_symbol"].upper())
    return syms
