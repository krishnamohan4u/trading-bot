"""SPY put-write backtest (cash-secured puts on T-bill collateral).

    .venv\\Scripts\\python -m app.options_backtest --start 2018-01-01

Every 21 trading days: sell 1-month SPY puts at a target delta, fully
collateralised (collateral = strike x 100 per contract), collateral earning
T-bill returns (BIL). Settled at expiry against SPY's close; then sell the next.

Option prices are MODELLED, not real quotes: Black-Scholes with implied
volatility from the VIX index (x `iv_scale`) and the 13-week T-bill rate (^IRX).
VIX approximates the implied volatility of slightly out-of-the-money 1-month
S&P 500 options; real fills differ. Selling receives the model price minus a
`haircut` (bid/ask), plus 0.65 USD commission per contract.
"""
import argparse
import math

import numpy as np
import pandas as pd

from .backtest import BARS_DIR, _metrics, load_bars

TRADING_DAYS = 252
FEE_PER_CONTRACT = 0.65


def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p):
    # Acklam's rational approximation (|error| < 1e-9).
    a = [-3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02, 1.383577518672690e02,
         -3.066479806614716e01, 2.506628277459239e00]
    b = [-5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02, 6.680131188771972e01,
         -1.328068155288572e01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00, -2.549732539343734e00,
         4.374664141464968e00, 2.938163982698783e00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00, 3.754408661907416e00]
    lo, hi = 0.02425, 1 - 0.02425
    if p < lo:
        q = math.sqrt(-2 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
               ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    if p > hi:
        return -_norm_ppf(1 - p)
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
           (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)


def bs_put(S, K, T, r, sigma):
    if T <= 0:
        return max(K - S, 0.0)
    sq = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / sq
    d2 = d1 - sq
    return K * math.exp(-r * T) * _norm_cdf(-d2) - S * _norm_cdf(-d1)


def strike_for_delta(S, T, r, sigma, put_delta):
    """Strike whose put has delta = -put_delta (e.g. 0.30)."""
    d1 = -_norm_ppf(put_delta)
    return S * math.exp(-(d1 * sigma * math.sqrt(T) - (r + 0.5 * sigma * sigma) * T))


def load_raw_close(symbol: str, start: str, end: str | None) -> pd.Series:
    """Unadjusted close (option strikes and payoffs use the real traded price)."""
    path = BARS_DIR / f"{symbol.replace('^', '_')}_raw.csv"
    need = pd.Timestamp(start) - pd.Timedelta(days=60)
    s = None
    if path.exists():
        s = pd.read_csv(path, index_col=0, parse_dates=True).iloc[:, 0]
        if s.index.min() > need + pd.Timedelta(days=7) or s.index.max() < pd.Timestamp.today() - pd.Timedelta(days=4):
            s = None
    if s is None:
        import yfinance as yf

        raw = yf.download(symbol, start=need.strftime("%Y-%m-%d"), auto_adjust=False, progress=False,
                          multi_level_index=False)
        s = raw["Close"].dropna()
        s.index = pd.to_datetime(s.index).tz_localize(None)
        BARS_DIR.mkdir(parents=True, exist_ok=True)
        s.to_frame("close").to_csv(path)
    return s if end is None else s[s.index <= pd.Timestamp(end)]


def putwrite_nav(start: str, end: str | None = None, put_delta: float = 0.30, cycle_days: int = 21,
                 iv_scale: float = 1.0, haircut: float = 0.05) -> tuple[pd.Series, dict]:
    """Daily NAV (starts at 1.0) of a fully collateralised SPY put-write, plus stats."""
    spy = load_raw_close("SPY", start, end)
    vix = load_raw_close("^VIX", start, end)
    irx = load_raw_close("^IRX", start, end)
    bil = load_bars("BIL", start, end)["close"]
    df = pd.concat({"S": spy, "vix": vix, "irx": irx, "bil": bil}, axis=1).ffill().dropna()
    df = df[df.index >= pd.Timestamp(start)]

    nav_cash = 1.0          # collateral + premiums, earning T-bill returns
    units = 0.0             # puts sold per 1.0 of NAV (1 unit = 1 share's worth)
    K = expiry_i = None
    out, cycles, losses = [], 0, []
    rows = list(df.itertuples())

    for i, row in enumerate(rows):
        if i > 0:
            nav_cash *= row.bil / rows[i - 1].bil
        r = row.irx / 100.0
        sigma = max(row.vix / 100.0 * iv_scale, 0.05)

        if K is not None and i >= expiry_i:  # expiry: settle
            payoff = max(K - row.S, 0.0) * units
            nav_cash -= payoff
            if payoff > 0:
                losses.append(payoff)
            K = None

        if K is None:  # sell the next put
            T = cycle_days / TRADING_DAYS
            K = round(strike_for_delta(row.S, T, r, sigma, put_delta))
            units = nav_cash / K  # fully collateralised
            premium = bs_put(row.S, K, T, r, sigma) * (1 - haircut)
            # One contract = 100 units: commission per unit is 0.65 / 100.
            nav_cash += units * premium - FEE_PER_CONTRACT * units / 100
            expiry_i = i + cycle_days
            cycles += 1

        T_left = max(expiry_i - i, 0) / TRADING_DAYS
        liability = units * bs_put(row.S, K, T_left, r, sigma) if T_left > 0 else units * max(K - row.S, 0)
        out.append((row.Index, nav_cash - liability))

    nav = pd.Series(dict(out))
    return nav, {"cycles": cycles, "losing_cycles": len(losses)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2018-01-01")
    ap.add_argument("--end", default=None)
    args = ap.parse_args()
    bil = load_bars("BIL", args.start, args.end)["close"]
    spy = load_bars("SPY", args.start, args.end)["close"]
    bil = bil[bil.index >= pd.Timestamp(args.start)]
    spy = spy[spy.index >= pd.Timestamp(args.start)]
    print(f"{'T-bills only (BIL)':26}", _metrics(bil))
    print(f"{'SPY buy and hold':26}", _metrics(spy))
    for delta in (0.15, 0.30, 0.50):
        nav, st = putwrite_nav(args.start, args.end, put_delta=delta)
        print(f"{f'put-write delta {delta:.2f}':26}", _metrics(nav),
              f"losing months {st['losing_cycles']}/{st['cycles']}")


if __name__ == "__main__":
    main()
