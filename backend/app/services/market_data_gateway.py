"""Unified MarketDataGateway facade over bfinance v3 (LakeClient, bf.policy, Ticker.profile).

Provides:
- Zero-network Lake health inspection & atomic delta sync (`lake_health`, `sync_lake`)
- Task-safe per-call `bf.policy(...)` isolation + public `Ticker.profile` access
- Nifty 50 TRI index history & Nifty 1D Rate risk-free rate from Lake
- Real AMFI Mutual Fund search, NAV history, and quantitative risk/return metrics
- Real NSE Derivatives / F&O summary (Option Chain, PCR, Max Pain, Continuous Futures, Participant OI, Ban List)
- Real NSE FII/DII flows & delivery data directly from Lake
"""

from __future__ import annotations

import asyncio
import copy
import logging
import math
import threading
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple, Union

from app.core.observability import record_cache_event
from app.services.cache_service import (
    cache_generation_is_current,
    get_cache_generation,
    get_runtime_cache_snapshot,
)

import bfinance as bf
import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


def _safe_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _safe_str(val: Any) -> Optional[str]:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return None
    s = str(val).strip()
    return s if s and s.upper() not in ("NAN", "NONE", "NAT") else None


def _lake_is_ready(lake: Any) -> bool:
    """Return True when LakeClient is ready for local or remote reads."""
    is_ready_fn = getattr(lake, "is_ready", None)
    if callable(is_ready_fn):
        return bool(is_ready_fn())
    return bool(getattr(lake, "has_local", False) or getattr(lake, "lake_url", None))


def _safe_date_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, (pd.Timestamp, datetime, date)):
        try:
            ts = pd.Timestamp(val)
            if pd.isna(ts):
                return None
            return ts.strftime("%Y-%m-%d")
        except Exception:
            return None
    s = _safe_str(val)
    if not s:
        return None
    try:
        ts = pd.to_datetime(s, errors="coerce")
        if pd.notna(ts):
            return pd.Timestamp(ts).strftime("%Y-%m-%d")
    except Exception:
        pass
    return s


def _scrub_json_scalar(val: Any) -> Any:
    """Scrub pandas/numpy scalars, NaN/Inf, and timestamps to JSON-safe Python values."""
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, np.bool_):
        return bool(val)
    if isinstance(val, (int, np.integer)):
        return int(val)
    if isinstance(val, (float, np.floating)):
        f = float(val)
        return f if math.isfinite(f) else None
    if isinstance(val, (pd.Timestamp, datetime, date)):
        return _safe_date_str(val)
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(val, str):
        return _safe_str(val)
    return val


def _extract_dated_rows(df: Optional[pd.DataFrame]) -> List[Dict[str, Any]]:
    """Normalize a DataFrame (with DatetimeIndex or Date column) into a list of raw row dicts."""
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return []
    work = df.copy()
    has_date_col = any(str(c).lower() in ("date", "tradedate", "month", "reportdate", "asofdate") for c in work.columns)
    if isinstance(work.index, pd.DatetimeIndex) or (
        not has_date_col and work.index.name is not None and work.index.name not in work.columns
    ):
        idx_name = work.index.name or "Date"
        work = work.reset_index()
        if "index" in work.columns and idx_name == "Date" and "Date" not in work.columns:
            work = work.rename(columns={"index": "Date"})
    return work.to_dict("records")


def _row_get_ci(row: Dict[str, Any], *candidates: str) -> Any:
    """Case-insensitive lookup across candidate column names."""
    for key in candidates:
        if key in row:
            return row[key]
    lowered = {str(k).lower(): v for k, v in row.items()}
    for key in candidates:
        lk = key.lower()
        if lk in lowered:
            return lowered[lk]
    return None


def _compute_max_pain(option_chain: List[Dict[str, Any]]) -> Optional[float]:
    """Compute exact option max-pain strike from CE/PE open interest."""
    strikes = sorted({row["strike"] for row in option_chain if row.get("strike") is not None})
    if not strikes:
        return None
    calls = [
        (r["strike"], float(r["open_interest"] or 0.0))
        for r in option_chain
        if r.get("option_type") == "CE" and r.get("strike") is not None
    ]
    puts = [
        (r["strike"], float(r["open_interest"] or 0.0))
        for r in option_chain
        if r.get("option_type") == "PE" and r.get("strike") is not None
    ]
    total_oi = sum(oi for _, oi in calls) + sum(oi for _, oi in puts)
    if (not calls and not puts) or total_oi <= 0.0:
        return None

    best_strike: Optional[float] = None
    best_pain: Optional[float] = None
    for s in strikes:
        pain = 0.0
        for k, oi in calls:
            if s > k:
                pain += (s - k) * oi
        for k, oi in puts:
            if s < k:
                pain += (k - s) * oi
        if best_pain is None or pain < best_pain:
            best_pain = pain
            best_strike = float(s)
    return best_strike


class MarketDataGateway:
    _RESPONSE_CACHE_TTL_SECONDS = 300.0
    _EMPTY_CACHE_TTL_SECONDS = 60.0
    _RESPONSE_CACHE_MAX_ENTRIES = 128
    _cache_lock = threading.RLock()
    _response_cache: "OrderedDict[Tuple[Any, ...], Tuple[float, int, float, Any]]" = OrderedDict()
    _profile_cache: "OrderedDict[Tuple[str, str], Tuple[float, int, Any]]" = OrderedDict()

    @classmethod
    def clear_cache(cls) -> None:
        """Clear in-memory response and profile TTL caches."""
        with cls._cache_lock:
            cls._response_cache.clear()
            cls._profile_cache.clear()

    @classmethod
    def _cache_get(cls, key: Tuple[Any, ...], generation: int) -> Optional[Any]:
        runtime_cfg = get_runtime_cache_snapshot()
        if runtime_cfg is not None and not runtime_cfg.enabled:
            record_cache_event("market_data_gateway", False)
            return None
        with cls._cache_lock:
            entry = cls._response_cache.get(key)
            if entry is None:
                record_cache_event("market_data_gateway", False)
                return None
            ts, entry_gen, ttl_seconds, payload = entry
            if entry_gen != generation or not cache_generation_is_current(generation):
                cls._response_cache.pop(key, None)
                record_cache_event("market_data_gateway", False)
                return None
            if time.monotonic() - ts > ttl_seconds:
                cls._response_cache.pop(key, None)
                record_cache_event("market_data_gateway", False)
                return None
            cls._response_cache.move_to_end(key)
            record_cache_event("market_data_gateway", True)
            return copy.deepcopy(payload)

    @classmethod
    def _cache_set(
        cls,
        key: Tuple[Any, ...],
        generation: int,
        payload: Any,
        *,
        ttl_seconds: Optional[float] = None,
    ) -> None:
        runtime_cfg = get_runtime_cache_snapshot()
        if runtime_cfg is not None and not runtime_cfg.enabled:
            return
        if not cache_generation_is_current(generation):
            return
        ttl = cls._RESPONSE_CACHE_TTL_SECONDS if ttl_seconds is None else float(ttl_seconds)
        with cls._cache_lock:
            cls._response_cache[key] = (time.monotonic(), generation, ttl, copy.deepcopy(payload))
            cls._response_cache.move_to_end(key)
            while len(cls._response_cache) > cls._RESPONSE_CACHE_MAX_ENTRIES:
                cls._response_cache.popitem(last=False)

    """Thin async gateway delegating Indian market reads to bfinance v3 LakeClient & live APIs."""

    @staticmethod
    def _lake():
        from bfinance.lake.client import default_lake

        return default_lake()

    @classmethod
    def get_profile_sync(
        cls,
        ticker: str,
        *,
        force_refresh: bool = False,
        policy: str = "lake_first",
        ticker_obj: Any = None,
    ) -> Any:
        """Fetch company profile via public Ticker.profile / get_profile() inside bf.policy().

        Preserves compatibility if a unit test injected a mock Ticker defining only `_ensure_profile`.
        """
        with bf.policy(policy):  # type: ignore[arg-type]
            t = ticker_obj if ticker_obj is not None else bf.Ticker(ticker)
            if type(t).__module__.startswith("bfinance."):
                generation = get_cache_generation()
                runtime_cfg = get_runtime_cache_snapshot()
                cache_enabled = runtime_cfg.enabled if runtime_cfg is not None else True
                pkey = (str(ticker or "").strip().upper(), str(policy))
                if not force_refresh and cache_enabled:
                    cached_prof = None
                    with cls._cache_lock:
                        entry = cls._profile_cache.get(pkey)
                        if entry is not None:
                            ts, entry_gen, candidate_prof = entry
                            if (
                                entry_gen == generation
                                and cache_generation_is_current(generation)
                                and time.monotonic() - ts <= cls._RESPONSE_CACHE_TTL_SECONDS
                            ):
                                cls._profile_cache.move_to_end(pkey)
                                cached_prof = candidate_prof
                            else:
                                cls._profile_cache.pop(pkey, None)
                    if cached_prof is not None:
                        record_cache_event("market_data_gateway_profile", True)
                        if ticker_obj is not None:
                            try:
                                ticker_obj._profile = cached_prof
                            except Exception:
                                pass
                        return cached_prof
                    record_cache_event("market_data_gateway_profile", False)
                prof = t.get_profile(force_refresh=force_refresh) if force_refresh else t.profile
                if (
                    cache_enabled
                    and cache_generation_is_current(generation)
                    and getattr(t, "_profile_degraded", False) is not True
                ):
                    with cls._cache_lock:
                        cls._profile_cache[pkey] = (time.monotonic(), generation, prof)
                        cls._profile_cache.move_to_end(pkey)
                        while len(cls._profile_cache) > cls._RESPONSE_CACHE_MAX_ENTRIES:
                            cls._profile_cache.popitem(last=False)
                return prof
            # Legacy test doubles may only stub `_ensure_profile` or monkeypatch bf.Ticker to a callable
            if hasattr(t, "get_profile") and callable(t.get_profile) and force_refresh:
                return t.get_profile(force_refresh=True)
            if hasattr(t, "profile") and not hasattr(t, "_ensure_profile"):
                return t.profile
            if hasattr(t, "_ensure_profile") and callable(t._ensure_profile):
                if force_refresh:
                    try:
                        return t._ensure_profile(force_refresh=True)
                    except TypeError:
                        return t._ensure_profile()
                return t._ensure_profile()
            return t.profile

    @classmethod
    async def lake_health(cls) -> Dict[str, Any]:
        """Return structured Data Lake health & per-dataset freshness matching frontend contract."""
        cfg = bf.get_config()
        try:
            raw = await asyncio.to_thread(cls._lake().health)
        except Exception as exc:
            logger.warning("Lake health check failed: %s", exc)
            return {
                "data_status": "unavailable",
                "has_local": False,
                "lake_dir": str(cfg.lake_dir) if cfg.lake_dir else None,
                "lake_url": cfg.lake_url,
                "policy": cfg.policy,
                "contract_version": None,
                "parquet_files": 0,
                "as_of": None,
                "datasets": {},
            }

        has_local = bool(raw.get("has_local", raw.get("mode") == "local" or bool(raw.get("parquet_files", 0))))
        parquet_files = int(raw.get("parquet_files", 0) or 0)
        latest_dates: Dict[str, Any] = raw.get("latest_dates") or {}
        datasets: Dict[str, Dict[str, Any]] = {}
        newest_date: Optional[str] = None
        for rel_path, dt_val in sorted(latest_dates.items()):
            dt_str = _safe_str(dt_val)
            datasets[rel_path] = {
                "latest_date": dt_str,
                "status": "available" if dt_str else "partial",
            }
            if dt_str and (newest_date is None or dt_str > newest_date):
                newest_date = dt_str

        if has_local and parquet_files > 0:
            data_status = "available"
        elif raw.get("lake_url"):
            data_status = "partial"
        else:
            data_status = "unavailable"

        return {
            "data_status": data_status,
            "has_local": has_local,
            "lake_dir": raw.get("lake_dir") or (str(cfg.lake_dir) if cfg.lake_dir else None),
            "lake_url": raw.get("lake_url") or cfg.lake_url,
            "policy": raw.get("policy") or cfg.policy,
            "contract_version": _safe_str(raw.get("contract_version")),
            "parquet_files": parquet_files,
            "as_of": newest_date or _safe_str(raw.get("generated_at")),
            "datasets": datasets,
        }

    @classmethod
    async def sync_lake(
        cls,
        *,
        profile: str = "core_longterm",
        concurrency: int = 4,
    ) -> Dict[str, Any]:
        """Run atomic delta sync via bfinance v3 LakeClient."""
        lake = cls._lake()
        res = await lake.sync_async(profile=profile, concurrency=concurrency)  # type: ignore[arg-type]
        return {
            "status": "ok",
            "profile": str(res.get("profile", profile)),
            "downloaded": int(res.get("downloaded", 0)),
            "up_to_date_skipped": int(res.get("up_to_date_skipped", 0)),
            "total_in_manifest": int(res.get("total_in_manifest", 0)),
            "contract_version": str(res.get("contract_version", "1.0.0")),
        }

    @classmethod
    async def get_index_history(
        cls,
        index_name: str = "NIFTY 50",
        *,
        start: Optional[date] = None,
        end: Optional[date] = None,
    ) -> pd.DataFrame:
        lake = cls._lake()
        if not _lake_is_ready(lake):
            return pd.DataFrame()
        return await asyncio.to_thread(lake.index_history, index_name, start=start, end=end)

    @staticmethod
    def _is_per_session_rf_basis(factors: pd.DataFrame) -> bool:
        """Return True when factor_returns metadata indicates 252-day per-session RF."""
        attrs = getattr(factors, "attrs", None)
        if not isinstance(attrs, dict):
            return False
        basis_map = attrs.get("bfinance_factor_basis")
        rf_basis = basis_map.get("RF") if isinstance(basis_map, dict) else None
        if rf_basis is None:
            return False
        token = str(rf_basis).strip().lower()
        return any(marker in token for marker in ("per_session", "252", "macro_rates"))

    @classmethod
    async def get_latest_risk_free_rate(cls) -> Optional[float]:
        """Return latest annualized Nifty 1D Rate from Lake (as decimal, e.g. 0.065), or None."""
        lake = cls._lake()
        if not _lake_is_ready(lake):
            return None
        try:
            factors = await asyncio.to_thread(lake.factor_returns)
            if not factors.empty and "RF" in factors.columns:
                rf_daily = pd.to_numeric(factors["RF"], errors="coerce").dropna()
                if cls._is_per_session_rf_basis(factors) and len(rf_daily) >= 1:
                    r_last = float(rf_daily.iloc[-1])
                    ann = (1.0 + r_last) ** 252.0 - 1.0 if r_last > -1.0 else float("nan")
                    if math.isfinite(ann) and 0.0 <= ann <= 0.30:
                        return round(ann, 6)
                elif len(rf_daily) >= 2:
                    r_last = float(rf_daily.iloc[-1])
                    delta_days = 1
                    try:
                        d_last = pd.Timestamp(rf_daily.index[-1])
                        d_prev = pd.Timestamp(rf_daily.index[-2])
                        diff = int((d_last - d_prev).days)
                        if diff > 0:
                            delta_days = diff
                    except Exception:
                        delta_days = 1
                    ann = (1.0 + r_last) ** (365.0 / float(delta_days)) - 1.0 if r_last > -1.0 else float("nan")
                    if math.isfinite(ann) and 0.0 <= ann <= 0.30:
                        return round(ann, 6)
        except Exception as exc:
            logger.debug("Lake factor_returns RF lookup failed: %s", exc)
        return None

    @classmethod
    async def get_fii_dii_flows(cls, *, lookback_days: int = 30) -> pd.DataFrame:
        lake = cls._lake()
        if not _lake_is_ready(lake):
            return pd.DataFrame()
        start = date.today() - timedelta(days=max(lookback_days * 2, 45))
        return await asyncio.to_thread(lake.fii_dii_flows, start=start)

    @classmethod
    async def get_fx_rates(
        cls,
        start: Optional[Union[str, date]] = None,
        end: Optional[Union[str, date]] = None,
    ) -> List[Dict[str, Any]]:
        """Return daily INR FX cross-rates (USD/EUR/GBP/JPY) from bfinance v3 as JSON-safe dicts."""
        generation = get_cache_generation()
        cache_key = ("fx_rates", str(start or ""), str(end or ""), id(bf.fx_rates))
        cached = cls._cache_get(cache_key, generation)
        if cached is not None:
            return cached

        try:
            df = await asyncio.to_thread(bf.fx_rates, start=start, end=end)
        except Exception as exc:
            logger.warning("bf.fx_rates lookup failed: %s", type(exc).__name__)
            cls._cache_set(cache_key, generation, [], ttl_seconds=cls._EMPTY_CACHE_TTL_SECONDS)
            return []

        records: List[Dict[str, Any]] = []
        for row in _extract_dated_rows(df):
            dt_str = _safe_date_str(_row_get_ci(row, "Date", "date"))
            if not dt_str:
                continue
            records.append(
                {
                    "date": dt_str,
                    "usdinr": _safe_float(_row_get_ci(row, "USDINR", "usdinr")),
                    "eurinr": _safe_float(_row_get_ci(row, "EURINR", "eurinr")),
                    "gbpinr": _safe_float(_row_get_ci(row, "GBPINR", "gbpinr")),
                    "jpyinr": _safe_float(_row_get_ci(row, "JPYINR", "jpyinr")),
                    "source": _safe_str(_row_get_ci(row, "Source", "source")),
                }
            )
        ttl = cls._RESPONSE_CACHE_TTL_SECONDS if records else cls._EMPTY_CACHE_TTL_SECONDS
        cls._cache_set(cache_key, generation, records, ttl_seconds=ttl)
        return records

    @classmethod
    async def get_macro_rates(
        cls,
        start: Optional[Union[str, date]] = None,
        end: Optional[Union[str, date]] = None,
    ) -> List[Dict[str, Any]]:
        """Return Indian macro interest rates & CPI from bfinance v3 as JSON-safe dicts."""
        generation = get_cache_generation()
        cache_key = ("macro_rates", str(start or ""), str(end or ""), id(bf.macro_rates))
        cached = cls._cache_get(cache_key, generation)
        if cached is not None:
            return cached

        try:
            df = await asyncio.to_thread(bf.macro_rates, start=start, end=end)
        except Exception as exc:
            logger.warning("bf.macro_rates lookup failed: %s", type(exc).__name__)
            cls._cache_set(cache_key, generation, [], ttl_seconds=cls._EMPTY_CACHE_TTL_SECONDS)
            return []

        records: List[Dict[str, Any]] = []
        for row in _extract_dated_rows(df):
            dt_str = _safe_date_str(_row_get_ci(row, "Date", "date"))
            if not dt_str:
                continue
            records.append(
                {
                    "date": dt_str,
                    "india_10y_pct": _safe_float(_row_get_ci(row, "India10Y_Pct", "india_10y_pct")),
                    "india_short_rate_pct": _safe_float(
                        _row_get_ci(row, "IndiaShortRate_Pct", "india_short_rate_pct")
                    ),
                    "rbi_repo_pct": _safe_float(_row_get_ci(row, "RBIRepo_Pct", "rbi_repo_pct")),
                    "india_cpi_index": _safe_float(_row_get_ci(row, "IndiaCPI_Index", "india_cpi_index")),
                    "source": _safe_str(_row_get_ci(row, "Source", "source")),
                }
            )
        ttl = cls._RESPONSE_CACHE_TTL_SECONDS if records else cls._EMPTY_CACHE_TTL_SECONDS
        cls._cache_set(cache_key, generation, records, ttl_seconds=ttl)
        return records

    @classmethod
    async def get_amfi_monthly_aum(
        cls,
        start: Optional[Union[str, date]] = None,
        end: Optional[Union[str, date]] = None,
        category: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return monthly AMFI mutual fund AUM & net flows from bfinance v3 as JSON-safe dicts."""
        try:
            df = await asyncio.to_thread(
                bf.amfi_monthly_aum, start=start, end=end, category=category
            )
        except Exception as exc:
            logger.warning("bf.amfi_monthly_aum lookup failed: %s", type(exc).__name__)
            return []

        records: List[Dict[str, Any]] = []
        for row in _extract_dated_rows(df):
            clean = {str(k): _scrub_json_scalar(v) for k, v in row.items()}
            dt_val = _safe_date_str(_row_get_ci(clean, "Date", "Month", "date", "month"))
            cat_val = _safe_str(_row_get_ci(clean, "Category", "category"))
            aum_val = _safe_float(_row_get_ci(clean, "AUM_Cr", "NetAUM_Cr", "aum_cr"))
            flow_val = _safe_float(_row_get_ci(clean, "NetFlow_Cr", "NetInflow_Cr", "net_flow_cr"))
            folios_val = _scrub_json_scalar(_row_get_ci(clean, "Folios", "folios"))
            clean.setdefault("date", dt_val)
            clean.setdefault("category", cat_val)
            clean.setdefault("aum_cr", aum_val)
            clean.setdefault("net_flow_cr", flow_val)
            clean.setdefault("folios", folios_val)
            records.append(clean)
        return records

    @classmethod
    async def get_fpi_monthly_flows(
        cls,
        start: Optional[Union[str, date]] = None,
        end: Optional[Union[str, date]] = None,
    ) -> List[Dict[str, Any]]:
        """Return monthly NSDL FPI net investment flows from Lake as JSON-safe dicts."""
        lake = cls._lake()
        if not _lake_is_ready(lake):
            return []
        try:
            df = await asyncio.to_thread(lake.fpi_monthly_flows, start=start, end=end)
        except Exception as exc:
            logger.warning("lake.fpi_monthly_flows lookup failed: %s", type(exc).__name__)
            return []

        records: List[Dict[str, Any]] = []
        for row in _extract_dated_rows(df):
            clean = {str(k): _scrub_json_scalar(v) for k, v in row.items()}
            dt_val = _safe_date_str(_row_get_ci(clean, "Date", "date"))
            eq_val = _safe_float(_row_get_ci(clean, "Equity_Net_Cr", "EquityNet_Cr", "equity_net_cr"))
            debt_val = _safe_float(_row_get_ci(clean, "Debt_Net_Cr", "DebtNet_Cr", "debt_net_cr"))
            hyb_val = _safe_float(_row_get_ci(clean, "Hybrid_Net_Cr", "HybridNet_Cr", "hybrid_net_cr"))
            tot_val = _safe_float(_row_get_ci(clean, "Total_Net_Cr", "TotalNet_Cr", "total_net_cr"))
            src_val = _safe_str(_row_get_ci(clean, "Source", "source"))
            clean.setdefault("date", dt_val)
            clean.setdefault("equity_net_cr", eq_val)
            clean.setdefault("debt_net_cr", debt_val)
            if hyb_val is not None:
                clean.setdefault("hybrid_net_cr", hyb_val)
            clean.setdefault("total_net_cr", tot_val)
            if src_val is not None:
                clean.setdefault("source", src_val)
            records.append(clean)
        return records

    @classmethod
    async def search_mutual_funds(
        cls,
        *,
        q: Optional[str] = None,
        category: Optional[str] = None,
        amc: Optional[str] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        lake = cls._lake()
        if not lake.has_local and not lake.lake_url:
            return {"data_status": "unavailable", "as_of": None, "count": 0, "schemes": []}
        generation = get_cache_generation()
        cache_key = ("mf_search", id(lake), q or "", category or "", amc or "", int(limit))
        cached = cls._cache_get(cache_key, generation)
        if cached is not None:
            return cached
        try:
            df = await asyncio.to_thread(
                lake.mutual_funds, search=q, category=category, amc=amc, limit=limit
            )
        except Exception as exc:
            logger.warning("Mutual funds search failed: %s", exc)
            return {"data_status": "unavailable", "as_of": None, "count": 0, "schemes": []}

        if df is None or df.empty:
            return {
                "data_status": "available" if lake.has_local else "unavailable",
                "as_of": None,
                "count": 0,
                "schemes": [],
            }

        schemes: List[Dict[str, Any]] = []
        latest_as_of: Optional[str] = None
        for r in df.to_dict("records"):
            code = _safe_str(r.get("SchemeCode") or r.get("scheme_code") or r.get("Code"))
            name = _safe_str(r.get("SchemeName") or r.get("scheme_name") or r.get("Name"))
            if not code or not name:
                continue
            nav_dt = _safe_str(r.get("Date") or r.get("NAVDate") or r.get("nav_date"))
            if nav_dt and (latest_as_of is None or nav_dt > latest_as_of):
                latest_as_of = nav_dt
            schemes.append(
                {
                    "scheme_code": code,
                    "scheme_name": name,
                    "amc": _safe_str(r.get("AMC") or r.get("FundHouse") or r.get("amc")),
                    "category": _safe_str(r.get("Category") or r.get("SchemeCategory") or r.get("category")),
                    "nav": _safe_float(r.get("NAV") if "NAV" in r else r.get("nav")),
                    "nav_date": nav_dt,
                }
            )
        result = {
            "data_status": "available",
            "as_of": latest_as_of,
            "count": len(schemes),
            "schemes": schemes,
        }
        cls._cache_set(cache_key, generation, result)
        return result

    @classmethod
    async def get_mutual_fund_detail(cls, scheme_code: str, *, days: int = 365) -> Dict[str, Any]:
        lake = cls._lake()
        if not lake.has_local and not lake.lake_url:
            return {
                "data_status": "unavailable",
                "scheme_code": str(scheme_code),
                "scheme_name": None,
                "latest_nav": None,
                "latest_date": None,
                "return_1y_pct": None,
                "annualized_vol_pct": None,
                "max_drawdown_pct": None,
                "history": [],
            }

        generation = get_cache_generation()
        cache_key = ("mf_detail", id(lake), str(scheme_code), int(days))
        cached = cls._cache_get(cache_key, generation)
        if cached is not None:
            return cached

        start_dt = date.today() - timedelta(days=max(int(days), 30))
        try:
            df = await asyncio.to_thread(lake.mutual_fund, scheme_code, start=start_dt)
        except Exception as exc:
            logger.warning("Mutual fund detail failed for %s: %s", scheme_code, exc)
            df = pd.DataFrame()

        if df is None or df.empty:
            return {
                "data_status": "unavailable",
                "scheme_code": str(scheme_code),
                "scheme_name": None,
                "latest_nav": None,
                "latest_date": None,
                "return_1y_pct": None,
                "annualized_vol_pct": None,
                "max_drawdown_pct": None,
                "history": [],
            }

        nav_col = next((c for c in ("NAV", "nav", "Close") if c in df.columns), None)
        if nav_col is None:
            return {
                "data_status": "unavailable",
                "scheme_code": str(scheme_code),
                "scheme_name": None,
                "latest_nav": None,
                "latest_date": None,
                "return_1y_pct": None,
                "annualized_vol_pct": None,
                "max_drawdown_pct": None,
                "history": [],
            }

        work = df.copy()
        if isinstance(work.index, pd.DatetimeIndex):
            dates = work.index
        elif "Date" in work.columns:
            dates = pd.to_datetime(work["Date"], errors="coerce")
        else:
            dates = pd.DatetimeIndex([])

        navs = pd.to_numeric(work[nav_col], errors="coerce")
        valid = (
            pd.DataFrame({"date": dates, "nav": navs})
            .dropna()
            .sort_values("date", kind="mergesort")
            .drop_duplicates(subset=["date"], keep="last")
            .reset_index(drop=True)
        )
        if valid.empty:
            return {
                "data_status": "unavailable",
                "scheme_code": str(scheme_code),
                "scheme_name": None,
                "latest_nav": None,
                "latest_date": None,
                "return_1y_pct": None,
                "annualized_vol_pct": None,
                "max_drawdown_pct": None,
                "history": [],
            }

        scheme_name = None
        for col in ("SchemeName", "scheme_name", "Name"):
            if col in work.columns:
                scheme_name = _safe_str(work[col].dropna().iloc[-1]) if not work[col].dropna().empty else None
                if scheme_name:
                    break

        nav_arr = valid["nav"].to_numpy(dtype=float)
        latest_nav = _safe_float(nav_arr[-1])
        latest_date = pd.Timestamp(valid["date"].iloc[-1]).strftime("%Y-%m-%d")

        return_1y_pct: Optional[float] = None
        if len(nav_arr) >= 2 and nav_arr[-1] > 0:
            last_ts = pd.Timestamp(valid["date"].iloc[-1])
            first_ts = pd.Timestamp(valid["date"].iloc[0])
            actual_days = int((last_ts - first_ts).days)
            # Anchor return_1y_pct strictly to the NAV closest to latest_date - 365 days
            # when >= 355 days of history exist; otherwise compute SEBI-compliant period return
            # only if caller requested a 1Y window with at least 355 days of data.
            if actual_days >= 355:
                target_ts = last_ts - pd.Timedelta(days=365)
                deltas = (valid["date"] - target_ts).abs()
                anchor_idx = int(deltas.idxmin())
                anchor_nav = float(valid.loc[anchor_idx, "nav"])
                anchor_days = int((last_ts - pd.Timestamp(valid.loc[anchor_idx, "date"])).days)
                if anchor_nav > 0 and anchor_days >= 300:
                    cagr_1y = ((float(nav_arr[-1]) / anchor_nav) ** (365.25 / float(anchor_days)) - 1.0) * 100.0
                    if math.isfinite(cagr_1y):
                        return_1y_pct = round(cagr_1y, 2)

        annualized_vol_pct: Optional[float] = None
        max_drawdown_pct: Optional[float] = None
        if len(nav_arr) >= 20:
            rets = np.diff(nav_arr) / nav_arr[:-1]
            rets = rets[np.isfinite(rets)]
            if len(rets) >= 19:
                vol = float(np.std(rets, ddof=1) * math.sqrt(252.0) * 100.0)
                if math.isfinite(vol):
                    annualized_vol_pct = round(vol, 2)
            running_max = np.maximum.accumulate(nav_arr)
            dd = (nav_arr / running_max) - 1.0
            mdd = float(np.min(dd) * 100.0)
            if math.isfinite(mdd):
                max_drawdown_pct = round(mdd, 2)

        history = [
            {"date": pd.Timestamp(r["date"]).strftime("%Y-%m-%d"), "nav": round(float(r["nav"]), 4)}
            for r in valid.to_dict("records")
        ]
        result = {
            "data_status": "available",
            "scheme_code": str(scheme_code),
            "scheme_name": scheme_name,
            "latest_nav": latest_nav,
            "latest_date": latest_date,
            "return_1y_pct": return_1y_pct,
            "annualized_vol_pct": annualized_vol_pct,
            "max_drawdown_pct": max_drawdown_pct,
            "history": history,
        }
        cls._cache_set(cache_key, generation, result)
        return result

    @classmethod
    async def get_derivatives_summary(cls, symbol: str = "NIFTY") -> Dict[str, Any]:
        lake = cls._lake()
        clean_sym = symbol.strip().upper().replace(".NS", "").replace(".BO", "")
        empty = {
            "data_status": "unavailable",
            "symbol": clean_sym,
            "as_of": None,
            "pcr_oi": None,
            "total_call_oi": None,
            "total_put_oi": None,
            "max_pain_strike": None,
            "expiries": [],
            "fo_ban_list": [],
            "option_chain": [],
            "futures": [],
            "participant_oi": [],
        }
        if not lake.has_local and not lake.lake_url:
            return empty

        generation = get_cache_generation()
        cache_key = ("derivatives_summary", id(lake), clean_sym)
        cached = cls._cache_get(cache_key, generation)
        if cached is not None:
            return cached

        oc_df, fut_df, poi_df, ban_df = await asyncio.gather(
            asyncio.to_thread(lake.option_chain, clean_sym),
            asyncio.to_thread(lake.continuous_futures, clean_sym, contract=1, start=date.today() - timedelta(days=90)),
            asyncio.to_thread(lake.participant_oi, start=date.today() - timedelta(days=30)),
            asyncio.to_thread(lake.fo_ban_list),
            return_exceptions=True,
        )
        oc_df = oc_df if isinstance(oc_df, pd.DataFrame) else pd.DataFrame()
        fut_df = fut_df if isinstance(fut_df, pd.DataFrame) else pd.DataFrame()
        poi_df = poi_df if isinstance(poi_df, pd.DataFrame) else pd.DataFrame()
        ban_df = ban_df if isinstance(ban_df, pd.DataFrame) else pd.DataFrame()

        option_chain: List[Dict[str, Any]] = []
        expiries_set: set[str] = set()
        as_of: Optional[str] = None
        total_call_oi = 0.0
        total_put_oi = 0.0
        has_oi = False

        spot_price: Optional[float] = None
        if not oc_df.empty:
            if "Date" in oc_df.columns:
                max_dt = pd.to_datetime(oc_df["Date"], errors="coerce").max()
                if pd.notna(max_dt):
                    as_of = pd.Timestamp(max_dt).strftime("%Y-%m-%d")
            for r in oc_df.to_dict("records"):
                opt_type = _safe_str(r.get("OptionType") or r.get("option_type"))
                if opt_type not in ("CE", "PE"):
                    continue
                strike = _safe_float(r.get("StrikePrice") if "StrikePrice" in r else r.get("Strike"))
                exp = _safe_str(r.get("ExpiryDate") or r.get("expiry"))
                if strike is None or exp is None:
                    continue
                exp_norm = pd.Timestamp(exp).strftime("%Y-%m-%d") if len(exp) >= 8 else exp
                expiries_set.add(exp_norm)
                underlying_val = _safe_float(
                    _row_get_ci(r, "UnderlyingPrice", "Underlying", "UnderlyingValue", "UndrlygPric", "Spot")
                )
                if spot_price is None and underlying_val is not None and underlying_val > 0:
                    spot_price = underlying_val
                oi = _safe_float(r.get("OpenInterest") if "OpenInterest" in r else r.get("OI"))
                if oi is not None:
                    has_oi = True
                    if opt_type == "CE":
                        total_call_oi += oi
                    else:
                        total_put_oi += oi
                option_chain.append(
                    {
                        "strike": strike,
                        "option_type": opt_type,
                        "expiry": exp_norm,
                        "close": _safe_float(r.get("Close")),
                        "open_interest": oi,
                        "volume": _safe_float(r.get("Volume") if "Volume" in r else r.get("Contracts")),
                        "underlying": underlying_val,
                    }
                )

        futures: List[Dict[str, Any]] = []
        if not fut_df.empty:
            for r in fut_df.tail(60).to_dict("records"):
                dt_s = _safe_str(r.get("Date"))
                exp_s = _safe_str(r.get("ExpiryDate"))
                if not dt_s or not exp_s:
                    continue
                dt_norm = pd.Timestamp(dt_s).strftime("%Y-%m-%d")
                exp_norm = pd.Timestamp(exp_s).strftime("%Y-%m-%d")
                if as_of is None or dt_norm > as_of:
                    as_of = dt_norm
                futures.append(
                    {
                        "date": dt_norm,
                        "symbol": clean_sym,
                        "expiry": exp_norm,
                        "close": _safe_float(r.get("Close")),
                        "open_interest": _safe_float(r.get("OpenInterest") if "OpenInterest" in r else r.get("OI")),
                        "volume": _safe_float(r.get("Volume") if "Volume" in r else r.get("Contracts")),
                    }
                )

        participant_oi: List[Dict[str, Any]] = []
        if not poi_df.empty:
            for r in poi_df.tail(40).to_dict("records"):
                dt_s = _safe_str(r.get("Date"))
                ct = _safe_str(r.get("Client Type") or r.get("ClientType"))
                if not dt_s or not ct:
                    continue
                fl = _safe_float(r.get("FutureIndexLong") if "FutureIndexLong" in r else r.get("Future Index Long"))
                fs = _safe_float(r.get("FutureIndexShort") if "FutureIndexShort" in r else r.get("Future Index Short"))
                net = (fl - fs) if (fl is not None and fs is not None) else None
                participant_oi.append(
                    {
                        "date": pd.Timestamp(dt_s).strftime("%Y-%m-%d"),
                        "client_type": ct,
                        "fut_idx_long": fl,
                        "fut_idx_short": fs,
                        "net_idx_fut": net,
                    }
                )

        fo_ban_list: List[str] = []
        if not ban_df.empty:
            sym_col = next((c for c in ("Symbol", "SECURITY", "symbol") if c in ban_df.columns), None)
            if sym_col:
                fo_ban_list = sorted({str(v).strip().upper() for v in ban_df[sym_col].dropna().tolist() if str(v).strip()})

        has_symbol_data = bool(option_chain or futures)
        has_market_data = bool(participant_oi or fo_ban_list)
        has_any = has_symbol_data or has_market_data
        pcr_oi = round(total_put_oi / total_call_oi, 4) if (has_oi and total_call_oi > 0) else None
        if option_chain and expiries_set:
            nearest_expiry = min(expiries_set)
            nearest_chain = [r for r in option_chain if r.get("expiry") == nearest_expiry]
            max_pain = _compute_max_pain(nearest_chain) if nearest_chain else _compute_max_pain(option_chain)
        else:
            max_pain = _compute_max_pain(option_chain) if option_chain else None

        if spot_price is None and futures:
            spot_price = _safe_float(futures[-1].get("close"))

        result = {
            "data_status": "available" if has_symbol_data else ("partial" if has_market_data else "unavailable"),
            "symbol": clean_sym,
            "as_of": as_of,
            "spot": spot_price,
            "pcr_oi": pcr_oi,
            "total_call_oi": total_call_oi if has_oi else None,
            "total_put_oi": total_put_oi if has_oi else None,
            "max_pain_strike": max_pain,
            "expiries": sorted(expiries_set),
            "fo_ban_list": fo_ban_list,
            "option_chain": option_chain[:500],
            "futures": futures,
            "participant_oi": participant_oi,
        }
        ttl = cls._RESPONSE_CACHE_TTL_SECONDS if has_any else cls._EMPTY_CACHE_TTL_SECONDS
        cls._cache_set(cache_key, generation, result, ttl_seconds=ttl)
        return result
