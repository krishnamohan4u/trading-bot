import pandas as pd
import numpy as np
from ib_insync import BarDataList
from typing import List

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

def compute_rsi(series: pd.Series, period: int = 14) -> float:
    if len(series) < period + 1:
        return np.nan

    delta = series.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = -delta.where(delta < 0, 0.0)

    avg_gain = gain.rolling(window=period, min_periods=period).mean().iloc[-1]
    avg_loss = loss.rolling(window=period, min_periods=period).mean().iloc[-1]

    if avg_loss == 0:
        return 100.0

    rs = avg_gain / avg_loss
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi

def compute_indicators(df: pd.DataFrame) -> dict:
    if df.empty or "close" not in df.columns:
        return {}

    close = df["close"]

    sma_50 = compute_sma(close, 50)
    sma_200 = compute_sma(close, 200)
    ret_1m = compute_return(close, 21)  # approx 1 month trading days
    ret_3m = compute_return(close, 63)  # approx 3 months
    avg_vol_30 = compute_avg_volume(df, 30)
    rsi_14 = compute_rsi(close, 14)
    current_price = close.iloc[-1]

    return {
        "current_price": current_price,
        "sma_50": sma_50,
        "sma_200": sma_200,
        "return_1m_pct": ret_1m,
        "return_3m_pct": ret_3m,
        "avg_volume_30d": avg_vol_30,
        "rsi_14": rsi_14,
    }
