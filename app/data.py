import numpy as np
import pandas as pd
from ib_insync import BarDataList


def bars_to_dataframe(bars: BarDataList) -> pd.DataFrame:
    if not bars:
        return pd.DataFrame()

    df = pd.DataFrame([{
        "date": b.date,
        "open": b.open,
        "high": b.high,
        "low": b.low,
        "close": b.close,
        "volume": b.volume,
    } for b in bars])

    if "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"])
        df.set_index("date", inplace=True)

    return df


def compute_sma(series: pd.Series, window: int) -> float:
    if len(series) < window:
        return np.nan
    return series.tail(window).mean()


def compute_return(series: pd.Series, days: int) -> float:
    if len(series) <= days:
        return np.nan
    old_price = series.iloc[-days - 1]
    current_price = series.iloc[-1]
    return (current_price - old_price) / old_price * 100


def compute_avg_volume(df: pd.DataFrame, window: int) -> float:
    if "volume" not in df.columns or len(df) < window:
        return np.nan
    return df["volume"].tail(window).mean()


def rsi_series(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = -delta.where(delta < 0, 0.0)
    avg_gain = gain.rolling(window=period, min_periods=period).mean()
    avg_loss = loss.rolling(window=period, min_periods=period).mean()
    rs = avg_gain / avg_loss
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.where(avg_loss != 0, 100.0).where(avg_gain.notna())


def compute_rsi(series: pd.Series, period: int = 14) -> float:
    if len(series) < period + 1:
        return np.nan
    return float(rsi_series(series, period).iloc[-1])


def atr_series(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Average true range: simple mean of the true range over `period` days."""
    prev_close = df["close"].shift(1)
    true_range = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return true_range.rolling(window=period, min_periods=period).mean()


def compute_atr(df: pd.DataFrame, period: int = 14) -> float:
    if not {"high", "low", "close"} <= set(df.columns) or len(df) < period + 1:
        return np.nan
    return float(atr_series(df, period).iloc[-1])


def indicator_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Every indicator for every day, using the same formulas as compute_indicators.

    Row t uses only data up to and including day t (no look-ahead), so the
    backtest sees exactly what the live scan would have seen that evening.
    """
    close = df["close"]
    out = pd.DataFrame(index=df.index)
    out["current_price"] = close
    out["sma_50"] = close.rolling(50, min_periods=50).mean()
    out["sma_200"] = close.rolling(200, min_periods=200).mean()
    out["return_1m_pct"] = (close / close.shift(21) - 1.0) * 100.0
    out["return_3m_pct"] = (close / close.shift(63) - 1.0) * 100.0
    out["avg_volume_30d"] = df["volume"].rolling(30, min_periods=30).mean()
    out["rsi_14"] = rsi_series(close, 14)
    out["atr_14"] = atr_series(df, 14)
    # Used by the pullback / breakout / momentum strategies.
    out["sma_5"] = close.rolling(5, min_periods=5).mean()
    out["sma_20"] = close.rolling(20, min_periods=20).mean()
    out["sma_100"] = close.rolling(100, min_periods=100).mean()
    out["rsi_2"] = rsi_series(close, 2)
    out["high_50_prev"] = df["high"].rolling(50, min_periods=50).max().shift(1)
    out["low_10_prev"] = df["low"].rolling(10, min_periods=10).min().shift(1)
    out["return_6m_pct"] = (close / close.shift(126) - 1.0) * 100.0
    # 12-month return excluding the latest month (standard momentum measure).
    out["return_12_1_pct"] = (close.shift(21) / close.shift(252) - 1.0) * 100.0
    out["volatility_60d_pct"] = close.pct_change().rolling(60, min_periods=60).std() * (252 ** 0.5) * 100
    # Minervini trend template / Turtle breakouts.
    out["sma_150"] = close.rolling(150, min_periods=150).mean()
    out["sma_200_1m_ago"] = out["sma_200"].shift(21)
    out["high_252"] = df["high"].rolling(252, min_periods=252).max()
    out["low_252"] = df["low"].rolling(252, min_periods=252).min()
    out["return_12m_pct"] = (close / close.shift(252) - 1.0) * 100.0
    out["high_20_prev"] = df["high"].rolling(20, min_periods=20).max().shift(1)
    out["high_55_prev"] = df["high"].rolling(55, min_periods=55).max().shift(1)
    out["low_20_prev"] = df["low"].rolling(20, min_periods=20).min().shift(1)
    return out


def compute_indicators(df: pd.DataFrame) -> dict:
    """Latest day's indicators: the last row of indicator_frame (same formulas as the backtest)."""
    if df.empty or "close" not in df.columns:
        return {}
    row = indicator_frame(df).iloc[-1]
    return {k: (np.nan if pd.isna(v) else float(v)) for k, v in row.items()}
