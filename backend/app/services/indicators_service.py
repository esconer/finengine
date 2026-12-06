"""
Technical indicator engine for Daisy Risk Engine.

Adapted from TauricResearch/TradingAgents, tradingagents/dataflows/stockstats_utils.py,
market_data_validator.py and y_finance.py
(Apache License 2.0, Copyright Tauric Research).

Modifications from the original:
- consumes this project's SQLite-backed DataService cache instead of per-symbol CSV files
- async service surface; CPU-bound stockstats work offloaded to a worker thread
- Indian ticker normalization inherited from DataService (.NS/.BO suffixing)
- indicator catalogue trimmed to the curated set the dashboard consumes

Licensed under the Apache License, Version 2.0.
"""

import asyncio
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from app.services.data_service import DataService
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# A vendor's latest OHLCV row this many calendar days before the requested date
# is treated as stale (TradingAgents MAX_OHLCV_STALE_DAYS).
MAX_STALE_DAYS = 10

# Curated indicator catalogue with usage guidance (TradingAgents best_ind_params).
SUPPORTED_INDICATORS: Dict[str, str] = {
    "close_50_sma": "50 SMA: medium-term trend direction; dynamic support/resistance. Lags price.",
    "close_200_sma": "200 SMA: long-term trend benchmark; golden/death cross setups.",
    "close_10_ema": "10 EMA: responsive short-term momentum; prone to noise in choppy markets.",
    "macd": "MACD: momentum via EMA differences; watch crossovers/divergence.",
    "macds": "MACD Signal: EMA smoothing of MACD line; crossovers trigger trades.",
    "macdh": "MACD Histogram: gap between MACD and signal; early divergence spotting.",
    "rsi": "RSI: momentum; 70/30 overbought/oversold thresholds.",
    "boll": "Bollinger Middle: 20 SMA basis of Bollinger Bands.",
    "boll_ub": "Bollinger Upper Band: ~2 std above middle; overbought/breakout zone.",
    "boll_lb": "Bollinger Lower Band: ~2 std below middle; oversold/reversal zone.",
    "atr": "ATR: average true range volatility; stop-loss sizing input.",
    "vwma": "VWMA: volume-weighted moving average; confirms trends with volume.",
    "mfi": "MFI: Money Flow Index; >80 overbought / <20 oversold using volume.",
}

DEFAULT_INDICATORS: tuple = (
    "close_10_ema", "close_50_sma", "close_200_sma",
    "rsi", "boll", "boll_ub", "boll_lb",
    "macd", "macds", "macdh", "atr",
)


class StaleMarketDataError(Exception):
    """Raised when cached OHLCV's latest row is far older than the requested date."""


# Our DataService stores lowercase columns (yfinance raw is Title-case);
# stockstats requires Date/Open/High/Low/Close/Volume.
_COLUMN_MAP = {
    "date": "Date", "open": "Open", "high": "High",
    "low": "Low", "close": "Close", "volume": "Volume", "adj_close": "Adj Close",
}


def _ensure_date_column(data: pd.DataFrame) -> pd.DataFrame:
    """Normalize to stockstats' expected schema: Date + Title-case OHLCV."""
    data = data.rename(columns={k: v for k, v in _COLUMN_MAP.items() if k in data.columns})
    if "Date" in data.columns:
        return data
    # Cache-hit path returns dates as the index instead of a column.
    out = data.reset_index()
    for candidate in ("date", "index", "Datetime"):
        if candidate in out.columns:
            return out.rename(columns={candidate: "Date"})
    # Index under any other name (e.g. "timestamp"): after reset_index the
    # first column holds the date axis — rename it rather than KeyError on
    # data["Date"] downstream.
    return out.rename(columns={out.columns[0]: "Date"})


def _clean_dataframe(data: pd.DataFrame) -> pd.DataFrame:
    """Parse dates, sort chronologically, and coerce numerics while preserving the price time axis."""
    data = _ensure_date_column(data)
    data["Date"] = pd.to_datetime(data["Date"], errors="coerce")
    data = data.dropna(subset=["Date"])
    if "Date" in data.columns and not data["Date"].is_monotonic_increasing:
        data = data.sort_values("Date", kind="mergesort").reset_index(drop=True)

    price_cols = [c for c in ["Open", "High", "Low", "Close", "Volume"] if c in data.columns]
    data[price_cols] = data[price_cols].apply(pd.to_numeric, errors="coerce")
    # Preserve genuine missing observations.  Dropping a missing Close row
    # would compress the time axis and make the next observation look adjacent
    # to the prior one; filling it would invent a price instead.
    return data


def assert_not_stale(data: pd.DataFrame, end_date: str) -> None:
    """Reject frames whose latest row is much older than the requested end date.

    Guards against serving year-old cached frames to indicators (a silent
    wrong-numbers failure mode identified by TradingAgents issue #1021).
    """
    if data is None or data.empty or "Date" not in data.columns:
        return
    requested = pd.to_datetime(end_date, errors="coerce")
    if pd.isna(requested):
        return
    latest = data["Date"].max().normalize()
    stale_days = (requested.normalize() - latest).days
    if stale_days > MAX_STALE_DAYS:
        raise StaleMarketDataError(
            f"Latest row is {latest.date()}, {stale_days} days before requested "
            f"{requested.date()} - refusing to compute indicators on stale data"
        )


def _wilder_smooth(series: pd.Series, period: int = 14) -> np.ndarray:
    """Wilder's recursive smoothing with an explicit N-bar SMA seed and min_periods=N.

    Bars before the N-th finite observation remain NaN. The N-th finite
    observation is seeded with the arithmetic mean of the first N finite
    values, and subsequent finite observations follow:
        S_t = (S_{t-1} * (period - 1) + x_t) / period
    NaN inputs emit NaN without poisoning the running state.
    """
    arr = pd.to_numeric(series, errors="coerce").to_numpy(dtype=float)
    n = len(arr)
    out = np.full(n, np.nan, dtype=float)
    if n < period or period < 1:
        return out

    seed_buf: list[float] = []
    running: Optional[float] = None
    for i in range(n):
        val = arr[i]
        if not np.isfinite(val):
            continue
        if running is None:
            seed_buf.append(float(val))
            if len(seed_buf) == period:
                running = float(sum(seed_buf) / period)
                out[i] = running
        else:
            running = (running * (period - 1) + float(val)) / period
            out[i] = running
    return out


def _compute_sync(df: pd.DataFrame, indicators: List[str]) -> pd.DataFrame:
    """Run stockstats computations; return original schema + indicator columns.

    stockstats' ``wrap()`` may lowercase base columns internally, so we never
    read prices back from the wrapped frame - we take indicator series
    positionally and merge onto our own normalized OHLCV.
    """
    from stockstats import wrap

    stock_df = wrap(df.copy())
    computed = {}
    for ind in indicators:
        if ind == "mfi":
            # NaN-safe 14-period Money Flow Index (0-100) avoiding stockstats cumsum NaN poisoning
            high = pd.to_numeric(df["High"], errors="coerce")
            low = pd.to_numeric(df["Low"], errors="coerce")
            close = pd.to_numeric(df["Close"], errors="coerce")
            vol = pd.to_numeric(df["Volume"], errors="coerce")
            tp = (high + low + close) / 3.0
            rmf = tp * vol
            tp_diff = tp.diff()
            pos_mf = np.where((tp_diff > 0.0) & rmf.notna(), rmf, np.where(rmf.notna() & tp_diff.notna(), 0.0, np.nan))
            neg_mf = np.where((tp_diff < 0.0) & rmf.notna(), rmf, np.where(rmf.notna() & tp_diff.notna(), 0.0, np.nan))
            pos_sum = pd.Series(pos_mf, index=df.index).rolling(14, min_periods=14).sum()
            neg_sum = pd.Series(neg_mf, index=df.index).rolling(14, min_periods=14).sum()
            total_mf = pos_sum + neg_sum
            mfi_vals = np.where(total_mf > 0.0, 100.0 * pos_sum / total_mf, np.nan)
            computed[ind] = np.asarray(mfi_vals, dtype=float)
        elif ind == "vwma":
            # NaN-safe 14-period Volume-Weighted Moving Average using Typical Price with matched valid mask
            high = pd.to_numeric(df["High"], errors="coerce")
            low = pd.to_numeric(df["Low"], errors="coerce")
            close = pd.to_numeric(df["Close"], errors="coerce")
            vol = pd.to_numeric(df["Volume"], errors="coerce")
            tp = (high + low + close) / 3.0
            valid_bar = tp.notna() & vol.notna() & (vol >= 0.0)
            tp_v = (tp * vol).where(valid_bar)
            v_masked = vol.where(valid_bar)
            num = tp_v.rolling(14, min_periods=14).sum()
            den = v_masked.rolling(14, min_periods=14).sum()
            vwma_vals = np.where(den > 0.0, num / den, np.nan)
            computed[ind] = np.asarray(vwma_vals, dtype=float)
        elif ind == "atr":
            # NaN-safe 14-period Wilder ATR with explicit 14-bar SMA seed and min_periods=14
            high = pd.to_numeric(df["High"], errors="coerce")
            low = pd.to_numeric(df["Low"], errors="coerce")
            close = pd.to_numeric(df["Close"], errors="coerce")
            prev_close = close.shift(1)
            hl = high - low
            hc = (high - prev_close).abs()
            lc = (low - prev_close).abs()
            tr = pd.concat([hl, hc, lc], axis=1).max(axis=1, skipna=False)
            # First bar has no prev_close: use high - low if finite
            if len(tr) > 0 and pd.isna(tr.iloc[0]) and pd.notna(hl.iloc[0]):
                tr.iloc[0] = hl.iloc[0]
            computed[ind] = _wilder_smooth(tr, period=14)
        elif ind == "rsi":
            # NaN-safe 14-period Wilder RSI with explicit 14-bar SMA seed and min_periods=14
            close = pd.to_numeric(df["Close"], errors="coerce")
            delta = close.diff()
            gain = delta.clip(lower=0.0)
            loss = (-delta).clip(lower=0.0)
            avg_gain = _wilder_smooth(gain, period=14)
            avg_loss = _wilder_smooth(loss, period=14)
            rsi_vals = np.full(len(df), np.nan, dtype=float)
            valid = np.isfinite(avg_gain) & np.isfinite(avg_loss)
            both_zero = valid & (avg_gain == 0.0) & (avg_loss == 0.0)
            loss_zero = valid & (avg_loss == 0.0) & (avg_gain > 0.0)
            normal = valid & (avg_loss > 0.0)
            rsi_vals[both_zero] = 50.0
            rsi_vals[loss_zero] = 100.0
            rs = np.divide(avg_gain[normal], avg_loss[normal])
            rsi_vals[normal] = 100.0 - (100.0 / (1.0 + rs))
            computed[ind] = rsi_vals
        else:
            _ = stock_df[ind]  # attribute access triggers lazy calculation
            computed[ind] = pd.to_numeric(stock_df[ind], errors="coerce").to_numpy()

    base_cols = [c for c in ["Date", "Open", "High", "Low", "Close", "Volume"] if c in df.columns]
    out = df[base_cols].reset_index(drop=True).copy()
    if len(stock_df) != len(out):
        raise ValueError("stockstats returned a different number of rows than input")
    required_inputs = {
        "close_10_ema": ("Close",),
        "close_50_sma": ("Close",),
        "close_200_sma": ("Close",),
        "rsi": ("Close",),
        "boll": ("Close",),
        "boll_ub": ("Close",),
        "boll_lb": ("Close",),
        "macd": ("Close",),
        "macds": ("Close",),
        "macdh": ("Close",),
        "atr": ("High", "Low", "Close"),
        "vwma": ("High", "Low", "Close", "Volume"),
        "mfi": ("High", "Low", "Close", "Volume"),
    }
    for ind, values in computed.items():
        # The installed stockstats implementation exposes MFI as a
        # positive/(positive+negative) fraction, while this service's public
        # contract documents the conventional 0–100 oscillator (>80/<20).
        # Convert at the adapter boundary rather than exposing two scales.
        # mfi is already computed on the conventional 0-100 scale above
        values = np.asarray(values, dtype=float).copy()
        needed = [column for column in required_inputs.get(ind, ()) if column in df.columns]
        if needed:
            invalid_inputs = df[needed].isna().any(axis=1).to_numpy(copy=True)
            if ind == "mfi":
                price_columns = [
                    column for column in ("Open", "High", "Low", "Close")
                    if column in df.columns
                ]
                prices = df[price_columns].to_numpy(dtype=float)
                invalid_prices = (
                    ~np.isfinite(prices).all(axis=1)
                    | (prices <= 0).any(axis=1)
                )
                invalid_inputs |= invalid_prices
            values[invalid_inputs] = np.nan
        out[ind] = values
    return out


class IndicatorsService:
    """Compute technical indicators on top of the shared market-data cache."""

    def __init__(self, db_session):
        self.data_service = DataService(db_session)

    def _resolve_dates(self, lookback_days: int, end_date: Optional[str]):
        # Fetch warmup in CALENDAR days (floor 365 ≈ 240+ trading rows even
        # after NSE holidays) so long-window indicators like close_200_sma
        # have enough history even when lookback_days itself is short.
        end = datetime.strptime(end_date, "%Y-%m-%d") if end_date else datetime.now()
        start = end - timedelta(days=int(lookback_days) + 380)
        return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")

    async def compute_window(
        self,
        ticker: str,
        indicators: Optional[List[str]] = None,
        lookback_days: int = 90,
        end_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Compute indicator series over a window ending at end_date (default today).
        Returns records of [{date, close, <indicator>...}], plus metadata.
        """
        requested = [i.strip() for i in (indicators or list(DEFAULT_INDICATORS)) if i.strip()]
        unknown = [i for i in requested if i not in SUPPORTED_INDICATORS]
        if unknown:
            raise ValueError(f"Unsupported indicators: {unknown}. Choose from {list(SUPPORTED_INDICATORS)}")

        start, end = self._resolve_dates(lookback_days, end_date)
        raw = await self.data_service.fetch_historical_data(ticker, start, end)
        if raw is None or raw.empty:
            raise ValueError(f"No OHLCV data available for {ticker}")

        df = _clean_dataframe(raw)
        df = df[df["Date"] <= pd.to_datetime(end)]
        assert_not_stale(df, end)

        stock_df = await asyncio.to_thread(_compute_sync, df, requested)

        cutoff = pd.Timestamp(end) - pd.Timedelta(days=lookback_days)
        out_df = stock_df[stock_df["Date"] >= cutoff]

        records = []
        for _, row in out_df.iterrows():
            close_value = row.get("Close")
            entry: Dict[str, Any] = {
                "date": row["Date"].strftime("%Y-%m-%d"),
                "close": None if pd.isna(close_value) else round(float(close_value), 2),
            }
            for ind in requested:
                val = row.get(ind)
                entry[ind] = None if pd.isna(val) else round(float(val), 4)
            records.append(entry)

        return {
            "ticker": ticker.upper(),
            "indicators": requested,
            "descriptions": {i: SUPPORTED_INDICATORS[i] for i in requested},
            "window": {"start": cutoff.strftime("%Y-%m-%d"), "end": end},
            "records": records,
        }

    async def verified_snapshot(
        self,
        ticker: str,
        end_date: Optional[str] = None,
        look_back_days: int = 30,
    ) -> Dict[str, Any]:
        """
        Deterministic ground-truth snapshot (TradingAgents build_verified_market_snapshot):
        latest verified OHLCV row + default indicator values + recent closes. No estimates.
        """
        # Output window must hold at least look_back_days trading rows
        # (2 calendar days per trading day + floor); indicator warmup inside
        # compute_window is handled by _resolve_dates' 365-day fetch floor.
        _, end = self._resolve_dates(0, end_date)
        result = await self.compute_window(
            ticker,
            list(DEFAULT_INDICATORS),
            lookback_days=max(look_back_days * 2, 60),
            end_date=end,
        )
        records = result["records"]
        if not records:
            raise ValueError(f"No verified rows for {ticker}")

        latest = records[-1]
        recent = [
            {"date": r["date"], "close": r["close"]} for r in records[-look_back_days:]
        ]
        return {
            "ticker": result["ticker"],
            "snapshot_date": latest["date"],
            "latest_row": latest,
            "recent_closes": recent,
            "note": (
                "Deterministic snapshot computed from cached OHLCV. Treat these exact "
                "numbers as source of truth; flag any conflicting tool output instead "
                "of reconciling."
            ),
        }
