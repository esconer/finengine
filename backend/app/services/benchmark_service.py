"""
Benchmark index service - serves NIFTY 50 TRI (when available in the local
bfinance lake) with honest fallback to NIFTY 50 (^NSEI) price-index returns.

The benchmark unlocks beta/alpha, R-squared, regime detection and honest
tear-sheet comparisons. Price-index fallback data flows through the existing
DataService cache (stock_timeseries table), so ^NSEI rows are fetched once per
TTL window.
"""

import asyncio
from datetime import datetime, timedelta
import inspect
import time
from typing import Optional

import numpy as np
import pandas as pd

from app.services.data_service import DataService, _to_naive_dates_series
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

BENCHMARK_SYMBOL = "^NSEI"  # NIFTY 50
BENCHMARK_NAME = "NIFTY 50"

# Close-price column candidates, in DataService (lowercase) and yfinance
# (Title-case) spellings — single source shared by frame and series readers.
_CLOSE_CANDIDATES = ("adj_close", "close", "Adj Close", "Close")

#: Legacy price-index return basis constant for `^NSEI`.
#:
#: `^NSEI` is a PRICE index. Its daily returns are `pct_change` of an index
#: LEVEL, so constituent dividends are not reinvested into them; a total-return
#: index compounds them back in. When the local bfinance lake provides NIFTY 50
#: Total Return Index (TRI) returns, `get_returns(..., basis="tri")` serves that
#: series and stamps `benchmark_basis="total_return_index"`. Whenever TRI data
#: is unavailable, the service falls back to `^NSEI` and explicitly stamps
#: `benchmark_basis="price_return_index"` (and legacy `benchmark_return_basis=
#: "price_index"`) with a dividend-omission disclosure rather than substituting
#: an ETF proxy or pretending a price index is a total-return index.
BENCHMARK_RETURN_BASIS = "price_index"

#: Normalized basis identifiers for API and service consumers.
BENCHMARK_BASIS_TRI = "total_return_index"
BENCHMARK_BASIS_PRICE = "price_return_index"

#: Human-readable disclosure strings attached to returned benchmark objects.
BENCHMARK_TRI_DISCLOSURE = (
    "Total-return index (NIFTY 50 TRI); constituent dividends are reinvested."
)
BENCHMARK_PRICE_DIVIDEND_DISCLOSURE = (
    "Price-return index (^NSEI); constituent dividends are not reinvested."
)

#: Attribute keys carrying the disclosure on the objects this service returns.
BENCHMARK_PRICE_COLUMN_ATTR = "benchmark_price_column"
BENCHMARK_RETURN_BASIS_ATTR = "benchmark_return_basis"
BENCHMARK_BASIS_ATTR = "benchmark_basis"
BENCHMARK_DISCLOSURE_ATTR = "benchmark_disclosure"

_VALID_BASES = {"tri", "price"}
_TRI_FETCH_TIMEOUT_SECONDS = 3.0
_TRI_BACKOFF_SECONDS = 60.0
# Keyed by callable identity so test monkeypatches bypass any cached failure
# from an unmocked offline lake call in the same process.
_tri_backoff_state: Optional[tuple[object, float]] = None


def resolve_close_column(df: pd.DataFrame) -> Optional[str]:
    """Which column of `df` supplied the price leg, or None if there is none.

    Single source for the `_CLOSE_CANDIDATES` order, so the column a disclosure
    NAMES is by construction the column a reader was actually served. The
    candidates run adjusted-close first, so a vendor response carrying both
    `adj_close` and `close` resolves to the adjusted leg — which for an INDEX is
    the same series, but that is a property of indices and not something a
    consumer of this service should have to know.
    """
    if df is None:
        return None
    return next((c for c in _CLOSE_CANDIDATES if c in df.columns), None)


def benchmark_basis_disclosure(df: pd.DataFrame) -> dict:
    """The `symbol` / `name` / basis block a benchmark-relative payload needs.

    Meant to be merged into a metadata block so the reader is told which index
    and which BASIS its relative figures were measured on, instead of inferring
    it from the symbol alone. `price_column` is None when the frame carried no
    close column at all: the measurement was then never taken, and the null says
    so rather than naming a column that was not there.
    """
    return {
        "symbol": BENCHMARK_SYMBOL,
        "name": BENCHMARK_NAME,
        "price_column": resolve_close_column(df),
        "return_basis": BENCHMARK_RETURN_BASIS,
    }


def _close_series(df: pd.DataFrame) -> Optional[pd.Series]:
    """Date-indexed close-price series from any DataService frame shape."""
    if df is None or df.empty:
        return None
    price_col = resolve_close_column(df)
    if price_col is None:
        return None
    values = df[price_col]
    idx: Optional[pd.DatetimeIndex] = None
    for dcol in ("date", "Date"):
        if dcol in df.columns:
            idx = pd.DatetimeIndex(_to_naive_dates_series(df[dcol]))
            break
    if idx is None and isinstance(df.index, pd.DatetimeIndex):
        idx = pd.DatetimeIndex(_to_naive_dates_series(df.index))
    if idx is None:
        return None
    s = pd.Series(values.to_numpy(), index=idx, name=price_col)
    s = s[s.index.notna()].sort_index(kind="mergesort")
    return s[~s.index.duplicated(keep="last")]


def _normalize_tri_series(
    raw: Optional[pd.Series],
    start_text: str,
    end_text: str,
) -> Optional[pd.Series]:
    """Normalize a TRI return series into a naive-date-indexed, finite Series."""
    if raw is None or not isinstance(raw, pd.Series) or raw.empty:
        return None
    idx = pd.DatetimeIndex(_to_naive_dates_series(raw.index))
    values = pd.to_numeric(raw, errors="coerce")
    series = pd.Series(values.to_numpy(dtype=float), index=idx, name="benchmark")
    series = series[series.index.notna()].sort_index(kind="mergesort")
    series = series[~series.index.duplicated(keep="last")]
    series = series.loc[
        (series.index >= pd.Timestamp(start_text))
        & (series.index <= pd.Timestamp(end_text))
    ]
    series = series[np.isfinite(series.to_numpy(dtype=float))]
    return series if not series.empty else None


async def _fetch_tri_returns(start_text: str, end_text: str) -> Optional[pd.Series]:
    """Attempt to load NIFTY 50 TRI daily returns from bfinance.lake off-thread."""
    global _tri_backoff_state

    try:
        import bfinance.lake as bf_lake
    except Exception as exc:  # noqa: BLE001
        logger.debug("bfinance.lake unavailable for TRI benchmark: %s", exc)
        return None

    fn = getattr(bf_lake, "benchmark_returns", None)
    if not callable(fn):
        return None

    if (
        _tri_backoff_state is not None
        and _tri_backoff_state[0] is fn
        and time.monotonic() < _tri_backoff_state[1]
    ):
        return None

    try:
        raw = await asyncio.wait_for(
            asyncio.to_thread(
                fn,
                index=BENCHMARK_NAME,
                basis="tri",
                start=start_text,
                end=end_text,
            ),
            timeout=_TRI_FETCH_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001
        _tri_backoff_state = (fn, time.monotonic() + _TRI_BACKOFF_SECONDS)
        logger.warning(
            "NIFTY 50 TRI unavailable from bfinance.lake (%s); falling back to %s price index",
            type(exc).__name__,
            BENCHMARK_SYMBOL,
        )
        return None

    series = _normalize_tri_series(raw, start_text, end_text)
    if series is None:
        return None

    _tri_backoff_state = None
    _attach_basis_disclosure(
        series,
        price_column="tri",
        return_basis=BENCHMARK_BASIS_TRI,
        benchmark_basis=BENCHMARK_BASIS_TRI,
        disclosure=BENCHMARK_TRI_DISCLOSURE,
    )
    return series


class BenchmarkService:
    """Fetch/cache the NIFTY 50 index and expose daily returns."""

    def __init__(self, db_session):
        self.data_service = DataService(db_session)

    async def ensure_history(
        self,
        days: int = 756,
        start: Optional[str] = None,
        end: Optional[str] = None,
    ):
        """Fetch ^NSEI through the shared cache for an explicit date window.

        ``start``/``end`` are part of the service contract so historical
        callers are not silently anchored to the server's current date.
        ``days`` remains the default-window convenience for existing callers.
        """
        end_dt = datetime.strptime(end, "%Y-%m-%d") if end else datetime.now()
        start_dt = (
            datetime.strptime(start, "%Y-%m-%d")
            if start
            else end_dt - timedelta(days=int(days))
        )
        return await self.data_service.fetch_historical_data(
            BENCHMARK_SYMBOL,
            start_dt.strftime("%Y-%m-%d"),
            end_dt.strftime("%Y-%m-%d"),
        )

    async def get_benchmark_df(self, days: int = 1100) -> Optional[pd.DataFrame]:
        """Date-indexed OHLCV DataFrame of the benchmark.

        Carries the basis disclosure in `df.attrs` (see
        `BENCHMARK_RETURN_BASIS`), set on the object that is actually returned
        rather than relying on `attrs` surviving the `copy()` and the index
        assignment above.
        """
        df = await self.ensure_history(days=days)
        if df is None or df.empty:
            return None
        out = df.copy()
        for dcol in ("date", "Date"):
            if dcol in out.columns:
                out.index = pd.to_datetime(out[dcol], errors="coerce")
                break
        close_col = resolve_close_column(out)
        result = out.dropna(subset=[close_col]) if close_col else out
        _attach_basis_disclosure(result, close_col)
        return result

    async def resolve_active_basis(self, days: int = 30) -> str:
        """Return ``total_return_index`` if NIFTY 50 TRI is available, else ``price_return_index``."""
        end_dt = datetime.now()
        start_dt = end_dt - timedelta(days=int(days))
        tri_returns = await _fetch_tri_returns(
            start_dt.strftime("%Y-%m-%d"),
            end_dt.strftime("%Y-%m-%d"),
        )
        return BENCHMARK_BASIS_TRI if tri_returns is not None else BENCHMARK_BASIS_PRICE

    async def get_returns(
        self,
        start: Optional[str] = None,
        end: Optional[str] = None,
        days: int = 756,
        basis: str = "tri",
    ) -> Optional[pd.Series]:
        """Daily simple returns of the benchmark, indexed by date.

        The fetch window is anchored to the requested ``end`` date, not to
        ``datetime.now()``.  This is essential for historical tear sheets and
        factor windows.

        When ``basis == "tri"`` (default), the service first tries to load
        NIFTY 50 Total Return Index daily returns from ``bfinance.lake`` via
        ``asyncio.to_thread``. If unavailable, it falls back cleanly to the
        cached ``^NSEI`` price-return series and stamps an explicit
        ``benchmark_basis="price_return_index"`` dividend-omission disclosure.

        The basis disclosure rides on the returned series in `series.attrs` (see
        `BENCHMARK_RETURN_BASIS`), so a consumer that holds this leg knows which
        index it is and whether dividends are in it WITHOUT having to re-derive
        it from the vendor column name. `attrs` is metadata only - it changes no
        value, no index and no name.
        """
        normalized_basis = str(basis).strip().lower()
        if normalized_basis not in _VALID_BASES:
            raise ValueError(
                f"Unsupported benchmark basis {basis!r}; expected one of {sorted(_VALID_BASES)}"
            )

        end_dt = datetime.strptime(end, "%Y-%m-%d") if end else datetime.now()
        start_dt = (
            datetime.strptime(start, "%Y-%m-%d")
            if start
            else end_dt - timedelta(days=int(days))
        )
        start_text = start_dt.strftime("%Y-%m-%d")
        end_text = end_dt.strftime("%Y-%m-%d")

        if normalized_basis == "tri":
            tri_returns = await _fetch_tri_returns(start_text, end_text)
            if tri_returns is not None:
                return tri_returns

        span_days = max(0, (end_dt - start_dt).days)
        fetch_days = max(int(days), span_days)

        # Keep compatibility with lightweight test doubles/older subclasses
        # that expose the historical ``ensure_history(days=...)`` signature.
        try:
            parameters = inspect.signature(self.ensure_history).parameters
        except (TypeError, ValueError):
            parameters = {}
        accepts_explicit_window = (
            "start" in parameters
            or "end" in parameters
            or any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            )
        )
        if accepts_explicit_window:
            df = await self.ensure_history(
                days=fetch_days, start=start_text, end=end_text
            )
        else:
            df = await self.ensure_history(days=fetch_days)

        series = _close_series(df)
        if series is None:
            logger.warning("No benchmark data available for %s", BENCHMARK_SYMBOL)
            return None

        series = series.loc[
            (series.index >= pd.Timestamp(start_text))
            & (series.index <= pd.Timestamp(end_text))
        ]
        returns = series.pct_change(fill_method=None).dropna()
        returns.name = "benchmark"
        # `series.name` IS the resolved column (`_close_series` names the series
        # after it), so the disclosure reads the resolution rather than
        # re-deriving it and risking a disagreement.
        _attach_basis_disclosure(returns, series.name)
        return returns if not returns.empty else None


def _attach_basis_disclosure(
    obj,
    price_column: Optional[str],
    *,
    return_basis: str = BENCHMARK_RETURN_BASIS,
    benchmark_basis: str = BENCHMARK_BASIS_PRICE,
    disclosure: str = BENCHMARK_PRICE_DIVIDEND_DISCLOSURE,
) -> None:
    """Stamp the basis disclosure onto a returned frame or series, in place.

    Only metadata: `attrs` carries no value, index or name, so this cannot move
    a number. `price_column` is stored even when it is None, because "no close
    column was present" is the answer a reader needs when a measurement was not
    taken - a missing key would be read as an unrecorded disclosure.
    """
    obj.attrs[BENCHMARK_PRICE_COLUMN_ATTR] = price_column
    obj.attrs[BENCHMARK_RETURN_BASIS_ATTR] = return_basis
    obj.attrs[BENCHMARK_BASIS_ATTR] = benchmark_basis
    obj.attrs[BENCHMARK_DISCLOSURE_ATTR] = disclosure
