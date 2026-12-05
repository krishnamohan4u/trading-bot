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
    return out


def compute_indicators(df: pd.DataFrame) -> dict:
    if df.empty or "close" not in df.columns:
        return {}

    close = df["close"]

    return {
        "current_price": close.iloc[-1],
        "sma_50": compute_sma(close, 50),
        "sma_200": compute_sma(close, 200),
        "return_1m_pct": compute_return(close, 21),  # approx 1 month of trading days
        "return_3m_pct": compute_return(close, 63),  # approx 3 months
        "avg_volume_30d": compute_avg_volume(df, 30),
        "rsi_14": compute_rsi(close, 14),
        "atr_14": compute_atr(df, 14),
    }
