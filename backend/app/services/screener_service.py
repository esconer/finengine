import math
"""
Screener Service for Indian Equities.
Provides institutional strategies: Coffee Can, Magic Formula, Debt-Free Compounders,
High Dividend Yield, and Undervalued Growth.
"""

import asyncio
import hashlib
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple
import pandas as pd

import bfinance as bf
from app.services.cache_service import (
    CacheService,
    cache_generation_is_current,
    get_cache_generation,
    get_runtime_cache_snapshot,
    ProviderUnavailableError,
)
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# Debt-free enforcement: Screener.in-style D/E ceiling. Applied as a
# finengine-side post-filter because the upstream bfinance
# debt_free_compounders definition does not check debt (logged for bfinance).
DEBT_FREE_MAX_DE_RATIO = 0.2

# L2 DB persistence (cointegration precedent: `_db_cache_keys` /
# `COINT_DB_TICKER` via `CacheService`/`AnalyticsCache`). AnalyticsCache.ticker
# is String(10) so the namespace is a short tag, not the strategy; the screen
# identity (strategy + universe hash + date) lives in metric_name (String(50)).
# TTL ~24h is governed by the injected CacheService's ttl_minutes.
SCREENER_DB_TICKER = "SCREENER"
SCREENER_DB_TTL_MINUTES = 24 * 60


def _db_cache_keys(strategy: str, universe_token: str, asof_date: str) -> Tuple[str, str]:
    """Collision-free (ticker, metric_name) for a strategy-universe-day."""
    return SCREENER_DB_TICKER, f"screen_{strategy}_{universe_token}_{asof_date}"


def _screen_ticker(sym: str) -> str:
    """Map a screen Symbol to a Yahoo ticker: numeric BSE scrips keep .BO."""
    s = str(sym).upper().strip()
    if s.endswith((".NS", ".BO")):
        return s
    if s.isdigit():
        return f"{s}.BO"
    return f"{s}.NS"


def _universe_cache_token(universe: Optional[List[str]]) -> str:
    if not universe:
        return "default"
    return hashlib.sha1("|".join(sorted(u.upper().strip() for u in universe)).encode("utf-8")).hexdigest()[:12]


async def _to_thread(func, *args, **kwargs):
    return await asyncio.to_thread(func, *args, **kwargs)


def _safe_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return default
    try:
        if pd.isna(val):
            return default
        fval = float(val)
        return fval if math.isfinite(fval) else default
    except (TypeError, ValueError):
        return default


def _first_finite_float(
    row: Mapping[str, Any],
    *keys: str,
    default: Optional[float] = None,
) -> Optional[float]:
    for key in keys:
        if key in row:
            val = _safe_float(row.get(key), None)
            if val is not None:
                return val
    return default


def _first_nonempty_str(row: Mapping[str, Any], *keys: str, default: str = "") -> str:
    for key in keys:
        if key in row:
            raw = row.get(key)
            if raw is None or (isinstance(raw, float) and math.isnan(raw)):
                continue
            text = str(raw).strip()
            if text:
                return text
    return default


def _dataframe_to_screen_records(
    df: pd.DataFrame,
    *,
    include_book_value: bool = True,
) -> List[Dict[str, Any]]:
    """Vectorized conversion of a screener DataFrame to API stock dicts (no iterrows)."""
    if df is None or df.empty:
        return []

    records = df.to_dict("records")
    results: List[Dict[str, Any]] = []
    for row in records:
        sym = _first_nonempty_str(row, "Symbol")
        item: Dict[str, Any] = {
            "symbol": sym,
            "ticker": _screen_ticker(sym),
            "name": _first_nonempty_str(row, "Name", default=sym),
            "price": _first_finite_float(row, "Price", "Close", default=0.0),
            "market_cap_cr": _first_finite_float(row, "MarketCap_Cr", default=0.0),
            "pe_ratio": _first_finite_float(row, "PE", default=None),
            "roce_pct": _first_finite_float(row, "ROCE_%", "ROCE_Pct", default=None),
            "roe_pct": _first_finite_float(row, "ROE_%", "ROE_Pct", default=None),
            "dividend_yield_pct": _first_finite_float(
                row, "DivYield_%", "DivYield_Pct", default=None
            ),
        }
        if include_book_value:
            item["book_value"] = _first_finite_float(
                row, "BookValue", "BookValue_Cr", default=None
            )
        results.append(item)
    return results


def _quote_duckdb_ident(col: str) -> str:
    return '"' + col.replace('"', '""') + '"'


def _resolve_screener_column(
    available_cols: set[str],
    candidates: Tuple[str, ...],
    filter_name: str,
) -> str:
    for col in candidates:
        if col in available_cols:
            return _quote_duckdb_ident(col)
    raise ValueError(
        f"Screener parquet schema missing required column for '{filter_name}' "
        f"(expected one of {', '.join(candidates)})"
    )


def query_screener_parquet(
    parquet_path: str | Path,
    *,
    min_roce: Optional[float] = None,
    min_roe: Optional[float] = None,
    max_pe: Optional[float] = None,
    min_mcap_cr: Optional[float] = None,
    min_div_yield: Optional[float] = None,
    universe: Optional[List[str]] = None,
    max_stocks: int = 50,
) -> List[Dict[str, Any]]:
    """Filter a local `market_screener_latest.parquet` directly via DuckDB SQL."""
    path = Path(parquet_path)
    if not path.is_file():
        return []

    import duckdb

    con = duckdb.connect(database=":memory:")
    try:
        desc_rows = con.execute(
            "DESCRIBE SELECT * FROM read_parquet(?)", [str(path)]
        ).fetchall()
        available_cols = {str(row[0]) for row in desc_rows}

        clauses: List[str] = ["1 = 1"]
        params: List[Any] = [str(path)]
        if min_roce is not None:
            roce_col = _resolve_screener_column(
                available_cols, ("ROCE_%", "ROCE_Pct"), "min_roce"
            )
            clauses.append(f"{roce_col} IS NOT NULL AND {roce_col} >= ?")
            params.append(float(min_roce))
        if min_roe is not None:
            roe_col = _resolve_screener_column(
                available_cols, ("ROE_%", "ROE_Pct"), "min_roe"
            )
            clauses.append(f"{roe_col} IS NOT NULL AND {roe_col} >= ?")
            params.append(float(min_roe))
        if max_pe is not None:
            pe_col = _resolve_screener_column(available_cols, ("PE",), "max_pe")
            clauses.append(f"{pe_col} IS NOT NULL AND {pe_col} > 0 AND {pe_col} <= ?")
            params.append(float(max_pe))
        if min_mcap_cr is not None:
            mcap_col = _resolve_screener_column(
                available_cols, ("MarketCap_Cr",), "min_mcap_cr"
            )
            clauses.append(f"{mcap_col} IS NOT NULL AND {mcap_col} >= ?")
            params.append(float(min_mcap_cr))
        if min_div_yield is not None:
            div_col = _resolve_screener_column(
                available_cols, ("DivYield_%", "DivYield_Pct"), "min_div_yield"
            )
            clauses.append(f"{div_col} IS NOT NULL AND {div_col} >= ?")
            params.append(float(min_div_yield))
        if universe:
            sym_col = _resolve_screener_column(
                available_cols, ("Symbol",), "universe"
            )
            norm_univ = [str(u).upper().strip() for u in universe]
            placeholders = ", ".join(["?"] * len(norm_univ))
            clauses.append(f"UPPER(TRIM(CAST({sym_col} AS VARCHAR))) IN ({placeholders})")
            params.extend(norm_univ)

        limit_val = max(1, int(max_stocks or 50))
        params.append(limit_val)

        sql = (
            f"SELECT * FROM read_parquet(?) "
            f"WHERE {' AND '.join(clauses)} "
            f"LIMIT ?"
        )
        df = con.execute(sql, params).df()
    finally:
        con.close()
    return _dataframe_to_screen_records(df, include_book_value=True)


class ScreenerService:
    """Quantitative stock screening engine backed by bfinance.screens."""

    _cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
    CACHE_TTL_SECONDS = 300  # 5 minutes cache

    def __init__(
        self,
        db_session=None,
        cache_service: Optional[CacheService] = None,
    ):
        self.db = db_session
        self.cache_service = cache_service

    STRATEGIES = {
        "coffee_can": {
            "name": "Coffee Can Portfolio",
            "description": "Saurabh Mukherjea Coffee Can Screen: ROCE > 15%, ROE > 15%, and Market Cap > ₹5,000 Cr",
            "screen_getter": lambda: bf.screens.coffee_can,
        },
        "magic_formula": {
            "name": "Magic Formula (India)",
            "description": "Joel Greenblatt Magic Formula: High ROCE (>= 20%) combined with attractive P/E valuation (<= 25)",
            "screen_getter": lambda: bf.screens.magic_formula,
        },
        "debt_free": {
            "name": "Debt Free Compounders",
            "description": "Negligible leverage (D/E <= 0.2), ROCE >= 20% and Market Cap > ₹10,000 Cr",
            "screen_getter": lambda: bf.screens.debt_free_compounders,
        },
        "high_dividend": {
            "name": "High Dividend Champions",
            "description": "Dividend champions: Yield >= 2.5% and ROCE >= 12% with stable cash generation",
            "screen_getter": lambda: bf.screens.high_dividend_yield,
        },
        "undervalued_growth": {
            "name": "Undervalued Growth",
            "description": "Growing businesses trading at reasonable multiples (P/E <= 22, ROE >= 15%)",
            "screen_getter": lambda: bf.screens.undervalued_growth,
        },
    }

    async def get_available_strategies(self) -> List[Dict[str, Any]]:
        """List all supported screening strategies."""
        return [
            {
                "key": key,
                "name": val["name"],
                "description": val["description"],
            }
            for key, val in self.STRATEGIES.items()
        ]

    async def _get_cached_screen(
        self,
        strategy: str,
        universe_token: str,
        asof_day: str,
        max_stocks: int,
    ) -> Optional[Dict[str, Any]]:
        """L2 DB lookup on L1 miss. Never fabricates: identity-checked, None on doubt."""
        if self.cache_service is None:
            return None
        try:
            db_ticker, metric_name = _db_cache_keys(strategy, universe_token, asof_day)
            cached = await self.cache_service.get_cached_analytics(
                ticker=db_ticker,
                metric_name=metric_name,
            )
            if not cached or not cached.get("model_params"):
                return None
            payload = cached["model_params"]
            if payload.get("strategy") != strategy or payload.get("universe_token") != universe_token:
                return None
            stored = payload.get("response")
            if not stored:
                return None
            # Stored payload was capped at its own max_stocks: slicing down to
            # a smaller request is exact; a larger request must recompute.
            stored_cap = payload.get("max_stocks") or 50
            want = max_stocks or 50
            if stored_cap < want:
                return None
            stocks = stored.get("stocks", [])[:want]
            return {**stored, "stocks": stocks, "count": len(stocks)}
        except Exception as exc:
            logger.debug("Screener L2 cache read error: %s", type(exc).__name__)
            return None

    async def _set_cached_screen(
        self,
        strategy: str,
        universe_token: str,
        asof_day: str,
        max_stocks: int,
        response_data: Dict[str, Any],
    ) -> None:
        """Write-through L2 store (best-effort; compute result never depends on it)."""
        if self.cache_service is None:
            return
        try:
            db_ticker, metric_name = _db_cache_keys(strategy, universe_token, asof_day)
            await self.cache_service.set_cached_analytics(
                ticker=db_ticker,
                metric_name=metric_name,
                metric_value=float(response_data.get("count", 0)),
                calculation_date=datetime.now(timezone.utc).replace(tzinfo=None),
                model_params={
                    "strategy": strategy,
                    "universe_token": universe_token,
                    "max_stocks": max_stocks or 50,
                    "response": response_data,
                },
            )
        except Exception as exc:
            logger.debug("Screener L2 cache write error: %s", type(exc).__name__)

    async def run_screen(
        self,
        strategy: str,
        universe: Optional[List[str]] = None,
        max_stocks: int = 50,
    ) -> Dict[str, Any]:
        """
        Execute prebuilt quantitative screener strategy.
        """
        strat_key = strategy.lower().strip()
        if strat_key not in self.STRATEGIES:
            raise ValueError(f"Unknown strategy '{strategy}'. Supported: {list(self.STRATEGIES.keys())}")

        strategy_meta = self.STRATEGIES[strat_key]

        # Check in-memory cache (universe is part of the key: a custom
        # universe must never be served default-universe results).
        universe_token = _universe_cache_token(universe)
        cache_key = f"{strat_key}_{max_stocks}_{universe_token}"
        now_ts = time.time()
        runtime_config = get_runtime_cache_snapshot()
        if self.cache_service is not None and hasattr(self.cache_service, "get_runtime_config"):
            try:
                runtime_config = await self.cache_service.get_runtime_config()
            except Exception as exc:
                logger.debug("Screener runtime cache config unavailable: %s", type(exc).__name__)
        cache_enabled = runtime_config.enabled if runtime_config is not None else True
        generation = get_cache_generation()
        if cache_key in self._cache and cache_enabled:
            entry = self._cache[cache_key]
            ts, cached_res = entry[0], entry[1]
            cached_generation = entry[2] if len(entry) > 2 else None
            if (
                now_ts - ts < self.CACHE_TTL_SECONDS
                and cached_generation in (None, generation)
                and cache_generation_is_current(generation)
            ):
                return cached_res

        # L2 DB cache on L1 miss (survives restarts; ~24h TTL).
        asof_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        l2_hit = await self._get_cached_screen(strat_key, universe_token, asof_day, max_stocks) if cache_enabled else None
        if l2_hit is not None:
            if cache_generation_is_current(generation):
                self._cache[cache_key] = (now_ts, l2_hit, generation)
            return l2_hit

        def _execute():
            screen = strategy_meta["screen_getter"]()
            # Scan the FULL universe: upstream slices symbols[:max_stocks]
            # before filtering, so passing max_stocks would silently skip
            # the tail of the universe. Cap the ranked results below.
            df = screen.run(universe=universe, max_stocks=None)
            return _dataframe_to_screen_records(df, include_book_value=True)

        try:
            results = await _to_thread(_execute)
            if strat_key == "debt_free":
                # Upstream debt_free_compounders does not check debt; enforce
                # D/E here (fail-closed: unknown leverage is excluded) so the
                # strategy name is not a mislabel.
                results = await self._enforce_debt_free(results)
            results = results[: max_stocks or 50]
            response_data = {
                "strategy": strat_key,
                "name": strategy_meta["name"],
                "description": strategy_meta["description"],
                "source": "bfinance",
                "count": len(results),
                "stocks": results,
            }
            if not cache_generation_is_current(generation):
                return {"strategy": strat_key, "name": strategy_meta["name"], "description": strategy_meta["description"], "count": 0, "stocks": [], "data_status": "unavailable"}
            if cache_enabled:
                self._cache[cache_key] = (now_ts, response_data, generation)
                await self._set_cached_screen(strat_key, universe_token, asof_day, max_stocks, response_data)
            return response_data
        except Exception as exc:
            logger.error("Error running screener %s: %s", strategy, type(exc).__name__)
            # Upstream/vendor failure is not the client's fault (B-06).
            raise ProviderUnavailableError("Screen execution failed", provider="bfinance") from exc

    async def _enforce_debt_free(self, results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Keep only matches with D/E <= ceiling (fail-closed on unknown)."""
        def _check():
            kept = []
            for r in results:
                try:
                    info = bf.Ticker(r.get("symbol", "")).info or {}
                    de = info.get("debtToEquity")
                    if de is not None:
                        de_val = float(de)
                        if math.isfinite(de_val) and 0.0 <= de_val <= DEBT_FREE_MAX_DE_RATIO:
                            kept.append(r)
                except Exception:
                    continue
            return kept

        try:
            return await _to_thread(_check)
        except Exception as exc:
            logger.error("Debt-free enforcement failed: %s", type(exc).__name__)
            raise ProviderUnavailableError("Debt-free provider unavailable", provider="bfinance") from exc

    async def run_custom_screen(
        self,
        min_roce: Optional[float] = None,
        min_roe: Optional[float] = None,
        max_pe: Optional[float] = None,
        min_mcap_cr: Optional[float] = None,
        min_div_yield: Optional[float] = None,
        max_stocks: int = 50,
    ) -> Dict[str, Any]:
        """
        Execute dynamic custom screen based on ratio criteria.

        Absence is not a value. A fundamental the provider did not return
        cannot satisfy a constraint on that fundamental, so it is excluded and
        reported under `unscored` rather than being replaced by a stand-in:
        `or 0.0` made an unscored name fail every min_roce while `or 999.0`
        let the same name pass every max_pe -- one absence, two opposite
        verdicts, both invented. Only the constraints the caller actually set
        gate the verdict; an unscreened field is not a question, so its
        absence leaves the row standing and is merely recorded.
        """
        cache_key = f"custom_{min_roce}_{min_roe}_{max_pe}_{min_mcap_cr}_{min_div_yield}_{max_stocks}"
        now_ts = time.time()
        runtime_config = get_runtime_cache_snapshot()
        if self.cache_service is not None and hasattr(self.cache_service, "get_runtime_config"):
            try:
                runtime_config = await self.cache_service.get_runtime_config()
            except Exception as exc:
                logger.debug("Screener runtime cache config unavailable: %s", type(exc).__name__)
        cache_enabled = runtime_config.enabled if runtime_config is not None else True
        generation = get_cache_generation()
        if cache_key in self._cache and cache_enabled:
            entry = self._cache[cache_key]
            ts, cached_res = entry[0], entry[1]
            cached_generation = entry[2] if len(entry) > 2 else None
            if (
                now_ts - ts < self.CACHE_TTL_SECONDS
                and cached_generation in (None, generation)
                and cache_generation_is_current(generation)
            ):
                return cached_res

        # (provider field, side-channel key) in declaration order.
        scored_fields = (
            ("returnOnCapitalEmployed", "roce"),
            ("returnOnEquity", "roe"),
            ("trailingPE", "pe"),
            ("marketCapInCr", "market_cap"),
            ("dividendYield", "dividend_yield"),
        )

        # `_filter` is handed to bf.Screen and invoked off the event loop
        # (_to_thread below), so the missing-field map is mutated on a worker
        # thread. Locked rather than leaning on the GIL: filter_fn is a plain
        # sync Callable with no stated concurrency contract, and a
        # read-modify-write counter would lose updates if bfinance ever drives
        # the predicate from a pool instead of one thread. Correct either way.
        missing_lock = threading.Lock()
        unscored: Dict[str, List[str]] = {}

        def _record(symbol: str, missing: List[str]) -> None:
            if not missing:
                return
            with missing_lock:
                unscored[symbol] = list(missing)

        def _filter(t: bf.Ticker) -> bool:
            info = t.info
            symbol = str(getattr(t, "symbol", "") or "")
            if not info:
                _record(symbol, [key for _, key in scored_fields])
                return False

            # `is None`, never truthiness: a measured 0.0 (dividendYield is 0.0
            # for every non-payer, 7 of 75 symbols in a 2026-10-03 sweep) is a
            # real reading and must not be confused with an absent one.
            roce = info.get("returnOnCapitalEmployed")
            roe = info.get("returnOnEquity")
            pe = info.get("trailingPE")
            mcap = info.get("marketCapInCr")
            # bfinance sets info["dividendYield"] = r.dividend_yield raw
            # PERCENT (models/company.py:19 "Dividend Yield %", quotes.py:241
            # no conversion) — *100 here admitted nearly every payer (B-13).
            div_yield = info.get("dividendYield")

            def _is_finite_num(val: Any) -> bool:
                if val is None or isinstance(val, bool):
                    return False
                try:
                    return math.isfinite(float(val))
                except (TypeError, ValueError):
                    return False

            _record(
                symbol,
                [key for field, key in scored_fields if not _is_finite_num(info.get(field))],
            )

            if min_roce is not None and (not _is_finite_num(roce) or float(roce) < min_roce):
                return False
            if min_roe is not None and (not _is_finite_num(roe) or float(roe) * 100 < min_roe):
                return False
            if max_pe is not None and (not _is_finite_num(pe) or float(pe) <= 0 or float(pe) > max_pe):
                return False
            if min_mcap_cr is not None and (not _is_finite_num(mcap) or float(mcap) < min_mcap_cr):
                return False
            if min_div_yield is not None and (not _is_finite_num(div_yield) or float(div_yield) < min_div_yield):
                return False

            return True

        def _execute():
            custom_screen = bf.Screen(
                name="Custom Screen",
                description="Custom multi-parameter equity screen",
                filter_fn=_filter,
            )
            df = custom_screen.run(max_stocks=None)
            return _dataframe_to_screen_records(df, include_book_value=False)

        try:
            results = await _to_thread(_execute)
            results = results[: max_stocks or 50]
            with missing_lock:
                # Snapshot after the worker joined: counts the whole scanned
                # universe, not just the capped slice, so a dropped name is
                # never hidden by a small max_stocks.
                dropped = {sym: list(fields) for sym, fields in unscored.items()}
            response_data = {
                "strategy": "custom",
                "name": "Custom Filter",
                "description": f"Custom filter: ROCE>={min_roce}, ROE>={min_roe}, PE<={max_pe}, Mcap>={min_mcap_cr}Cr",
                "source": "bfinance",
                "count": len(results),
                "stocks": results,
                # Side channel naming every ticker the provider could not
                # score and the fields it was missing, so an empty or short
                # result is explainable instead of silent. ScreenerResponse has
                # no field for it, so pydantic's default extra='ignore' drops
                # it on the wire; this is observable at the service layer and
                # needs schemas.py to reach the client.
                "unscored": {"count": len(dropped), "symbols": dropped},
            }
            if cache_enabled and cache_generation_is_current(generation):
                self._cache[cache_key] = (now_ts, response_data, generation)
            return response_data
        except Exception as exc:
            logger.error("Error running custom screener: %s", type(exc).__name__)
            raise ProviderUnavailableError("Custom screen execution failed", provider="bfinance") from exc


_screener_service: Optional[ScreenerService] = None


def get_screener_service(
    db_session=None,
    cache_service: Optional[CacheService] = None,
) -> ScreenerService:
    global _screener_service
    if _screener_service is None:
        _screener_service = ScreenerService(db_session=db_session, cache_service=cache_service)
    return _screener_service
