"""Local-first corporate filings wire, bulk/block deals feed, and SQLite alert rules engine."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import copy
import math
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple, Union

from sqlalchemy.engine import make_url

from app.config import settings
from app.core.observability import record_cache_event
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

VALID_RULE_TYPES = frozenset(
    {
        "price_above",
        "price_below",
        "drawdown_pct",
        "promoter_pledge_gt",
    }
)

_METRIC_KEYS_BY_RULE_TYPE: Dict[str, tuple[str, ...]] = {
    "price_above": ("price", "last_price", "close", "ltp"),
    "price_below": ("price", "last_price", "close", "ltp"),
    "drawdown_pct": ("drawdown_pct", "max_drawdown_pct", "drawdown"),
    "promoter_pledge_gt": ("promoter_pledge_pct", "promoter_pledge", "pledge_pct"),
}

_CREATE_RULES_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS local_alert_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    rule_type TEXT NOT NULL,
    threshold REAL NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    label TEXT,
    last_triggered_at TEXT,
    last_value REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_finite_float(
    value: Any,
    *,
    field_name: str = "value",
    reject: bool = False,
) -> Optional[float]:
    """Convert value to a finite Python float, rejecting booleans and NaN/Inf."""
    if value is None or isinstance(value, bool):
        if reject:
            raise ValueError(f"{field_name} must be a finite number")
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        if reject:
            raise ValueError(f"{field_name} must be a finite number") from exc
        return None
    if not math.isfinite(numeric):
        if reject:
            raise ValueError(f"{field_name} must be a finite number (NaN/Inf not allowed)")
        return None
    return numeric


def scrub_non_finite(value: Any) -> Any:
    """Recursively sanitize NaN/Inf floats and non-JSON scalar types to JSON-safe values."""
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): scrub_non_finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_non_finite(v) for v in value]
    # Handle pandas/numpy scalars without hard-requiring numpy/pandas imports
    item_fn = getattr(value, "item", None)
    if callable(item_fn):
        try:
            return scrub_non_finite(item_fn())
        except Exception:
            pass
    isoformat_fn = getattr(value, "isoformat", None)
    if callable(isoformat_fn):
        try:
            return isoformat_fn()
        except Exception:
            pass
    # Catch pandas NaT / NA objects
    if str(value) in {"NaT", "<NA>", "nan", "NaN", "inf", "-inf"}:
        return None
    return str(value)


def _normalize_ticker(ticker: str) -> str:
    cleaned = (ticker or "").strip().upper()
    if not cleaned:
        raise ValueError("ticker must be a non-empty string")
    return cleaned


def _strip_exchange_suffix(ticker: str) -> str:
    if ticker.endswith((".NS", ".BO")) and len(ticker) > 3:
        return ticker[:-3]
    return ticker


def _norm_sym(ticker: str) -> str:
    cleaned = _strip_exchange_suffix((ticker or "").strip().upper())
    if cleaned.endswith("-EQ") and len(cleaned) > 3:
        cleaned = cleaned[:-3]
    return cleaned


def _lookup_ticker_metrics(
    rule_ticker: str,
    normalized_metrics: Dict[str, Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Match rule ticker against metrics map handling RELIANCE <-> RELIANCE.NS/.BO."""
    norm = _normalize_ticker(rule_ticker)
    if norm in normalized_metrics:
        return normalized_metrics[norm]
    base = _strip_exchange_suffix(norm)
    if base != norm:
        if base in normalized_metrics:
            return normalized_metrics[base]
    else:
        for suffix in (".NS", ".BO"):
            candidate = f"{norm}{suffix}"
            if candidate in normalized_metrics:
                return normalized_metrics[candidate]
    return None


def _clamp_limit(limit: int) -> int:
    try:
        n = int(limit)
    except (TypeError, ValueError):
        return 50
    return max(1, min(n, 500))


def _resolve_default_alerts_db_path() -> Path:
    env_override = os.getenv("FINENGINE_ALERTS_DB_PATH", "").strip()
    if env_override:
        return Path(env_override).expanduser()
    try:
        url = make_url(settings.database_url)
        if url.get_backend_name() == "sqlite" and url.database:
            if url.database != ":memory:" and not url.database.startswith("file:"):
                return Path(url.database).expanduser().parent / "local_alerts.db"
    except Exception:
        pass
    return Path("./data/local_alerts.db")


def _records_from_obj(obj: Any) -> List[Dict[str, Any]]:
    """Convert a DataFrame, list of dicts, or dict payload into scrubbed record dicts."""
    if obj is None:
        return []
    to_dict_fn = getattr(obj, "to_dict", None)
    if callable(to_dict_fn):
        try:
            if getattr(obj, "empty", False):
                return []
            raw = to_dict_fn(orient="records")
            if isinstance(raw, list):
                return [scrub_non_finite(r) for r in raw if isinstance(r, dict)]
        except Exception:
            return []
    if isinstance(obj, list):
        return [scrub_non_finite(r) for r in obj if isinstance(r, dict)]
    if isinstance(obj, dict):
        return [scrub_non_finite(obj)]
    return []


def _extract_metric(metrics: Dict[str, Any], rule_type: str) -> tuple[bool, Optional[float]]:
    """Return (key_present, finite_value_or_none) for a ticker's metric map."""
    for key in _METRIC_KEYS_BY_RULE_TYPE[rule_type]:
        if key in metrics:
            return True, _parse_finite_float(metrics[key], reject=False)
    return False, None


def _check_rule_condition(rule_type: str, value: float, threshold: float) -> bool:
    if not (math.isfinite(value) and math.isfinite(threshold)):
        return False
    if rule_type == "price_above":
        return value > threshold
    if rule_type == "price_below":
        return value < threshold
    if rule_type == "drawdown_pct":
        if threshold < 0:
            return value <= threshold
        effective = abs(value) if value < 0 else value
        return effective >= threshold
    if rule_type == "promoter_pledge_gt":
        return value > threshold
    return False


class FilingsAlertsService:
    """Self-bootstrapping SQLite alert rules engine + local-first filings/deals wire."""

    _FEED_CACHE_TTL_POPULATED = 300.0
    _FEED_CACHE_TTL_EMPTY = 60.0
    _FEED_CACHE_MAX_ENTRIES = 128

    def __init__(
        self,
        db_path: Optional[Union[str, Path]] = None,
        bfinance_loader: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._db_path = Path(db_path).expanduser() if db_path is not None else _resolve_default_alerts_db_path()
        self._bfinance_loader = bfinance_loader
        self._feed_cache_lock = threading.RLock()
        self._feed_cache: "OrderedDict[Tuple[Any, ...], Tuple[float, float, List[Dict[str, Any]]]]" = OrderedDict()
        self._init_schema()

    def clear_cache(self) -> None:
        """Clear in-memory filings and deals TTL cache."""
        with self._feed_cache_lock:
            self._feed_cache.clear()

    def _feed_cache_get(self, key: Tuple[Any, ...]) -> Optional[List[Dict[str, Any]]]:
        from app.services.cache_service import (
            cache_generation_is_current,
            get_runtime_cache_snapshot,
        )

        runtime_cfg = get_runtime_cache_snapshot()
        if runtime_cfg is not None and not runtime_cfg.enabled:
            return None
        with self._feed_cache_lock:
            entry = self._feed_cache.get(key)
            if entry is None:
                record_cache_event("filings_alerts", False)
                return None
            ts, ttl, entry_gen, payload = entry
            if not cache_generation_is_current(entry_gen) or time.monotonic() - ts > ttl:
                self._feed_cache.pop(key, None)
                record_cache_event("filings_alerts", False)
                return None
            self._feed_cache.move_to_end(key)
            record_cache_event("filings_alerts", True)
            return copy.deepcopy(payload)

    def _feed_cache_set(
        self,
        key: Tuple[Any, ...],
        payload: List[Dict[str, Any]],
        *,
        generation: Optional[int] = None,
    ) -> None:
        from app.services.cache_service import (
            cache_generation_is_current,
            get_cache_generation,
            get_runtime_cache_snapshot,
        )

        runtime_cfg = get_runtime_cache_snapshot()
        if runtime_cfg is not None and not runtime_cfg.enabled:
            return
        gen = generation if generation is not None else get_cache_generation()
        if not cache_generation_is_current(gen):
            return
        ttl = self._FEED_CACHE_TTL_POPULATED if payload else self._FEED_CACHE_TTL_EMPTY
        with self._feed_cache_lock:
            self._feed_cache[key] = (time.monotonic(), ttl, gen, copy.deepcopy(payload))
            self._feed_cache.move_to_end(key)
            while len(self._feed_cache) > self._FEED_CACHE_MAX_ENTRIES:
                self._feed_cache.popitem(last=False)

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        if str(self._db_path) != ":memory:":
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        if str(self._db_path) != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connection() as conn:
            conn.execute(_CREATE_RULES_TABLE_SQL)
            conn.commit()

    def _row_to_dict(self, row: sqlite3.Row) -> Dict[str, Any]:
        return scrub_non_finite(
            {
                "id": int(row["id"]),
                "ticker": str(row["ticker"]),
                "rule_type": str(row["rule_type"]),
                "threshold": _parse_finite_float(row["threshold"], reject=False),
                "enabled": bool(row["enabled"]),
                "label": row["label"],
                "last_triggered_at": row["last_triggered_at"],
                "last_value": _parse_finite_float(row["last_value"], reject=False),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )

    # ---- Alert Rules CRUD --------------------------------------------------

    def list_rules(
        self,
        *,
        ticker: Optional[str] = None,
        enabled_only: bool = False,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if ticker is not None and ticker.strip():
            clauses.append("ticker = ?")
            params.append(_normalize_ticker(ticker))
        if enabled_only:
            clauses.append("enabled = 1")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT * FROM local_alert_rules {where_sql} ORDER BY id ASC"
        with self._connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def get_rule(self, rule_id: int) -> Optional[Dict[str, Any]]:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM local_alert_rules WHERE id = ?",
                (int(rule_id),),
            ).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def create_rule(
        self,
        *,
        ticker: str,
        rule_type: str,
        threshold: float,
        enabled: bool = True,
        label: Optional[str] = None,
    ) -> Dict[str, Any]:
        norm_ticker = _normalize_ticker(ticker)
        norm_type = (rule_type or "").strip().lower()
        if norm_type not in VALID_RULE_TYPES:
            raise ValueError(
                f"Unsupported rule_type '{rule_type}'. Must be one of: {', '.join(sorted(VALID_RULE_TYPES))}"
            )
        clean_threshold = _parse_finite_float(threshold, field_name="threshold", reject=True)
        now = _utc_now_iso()
        clean_label = label.strip() if isinstance(label, str) and label.strip() else None

        with self._connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO local_alert_rules (
                    ticker, rule_type, threshold, enabled, label,
                    last_triggered_at, last_value, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?)
                """,
                (
                    norm_ticker,
                    norm_type,
                    clean_threshold,
                    1 if enabled else 0,
                    clean_label,
                    now,
                    now,
                ),
            )
            rule_id = int(cursor.lastrowid)
            row = conn.execute(
                "SELECT * FROM local_alert_rules WHERE id = ?",
                (rule_id,),
            ).fetchone()
            conn.commit()
        return self._row_to_dict(row)

    def toggle_rule(self, rule_id: int, enabled: bool) -> Optional[Dict[str, Any]]:
        now = _utc_now_iso()
        with self._connection() as conn:
            cursor = conn.execute(
                """
                UPDATE local_alert_rules
                SET enabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (1 if enabled else 0, now, int(rule_id)),
            )
            if cursor.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM local_alert_rules WHERE id = ?",
                (int(rule_id),),
            ).fetchone()
            conn.commit()
        return self._row_to_dict(row)

    def delete_rule(self, rule_id: int) -> bool:
        with self._connection() as conn:
            cursor = conn.execute(
                "DELETE FROM local_alert_rules WHERE id = ?",
                (int(rule_id),),
            )
            conn.commit()
            return cursor.rowcount > 0

    # ---- Rule Evaluation ---------------------------------------------------

    def _load_bfinance(self) -> Any:
        if self._bfinance_loader is not None:
            return self._bfinance_loader()
        try:
            import bfinance as bf  # type: ignore[import-untyped]

            return bf
        except Exception:
            return None

    def _fetch_live_metrics(self, tickers: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """Best-effort live metric lookup via bfinance; never raises offline."""
        bf = self._load_bfinance()
        if bf is None:
            return {}
        metrics: Dict[str, Dict[str, Any]] = {}
        for ticker in tickers:
            entry: Dict[str, Any] = {}
            try:
                t_obj = bf.Ticker(ticker)
                fast_info = getattr(t_obj, "fast_info", None)
                if isinstance(fast_info, dict):
                    price = _parse_finite_float(
                        fast_info.get("last_price") or fast_info.get("lastPrice"),
                        reject=False,
                    )
                    if price is not None:
                        entry["price"] = price
                elif fast_info is not None:
                    price = _parse_finite_float(
                        getattr(fast_info, "last_price", None),
                        reject=False,
                    )
                    if price is not None:
                        entry["price"] = price
            except Exception as exc:
                logger.debug("Live metric fetch failed for %s: %s", ticker, type(exc).__name__)
            if entry:
                metrics[ticker] = entry
        return metrics

    def evaluate_rules(
        self,
        metrics_by_ticker: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Evaluate all enabled alert rules against injected or live metrics."""
        rules = self.list_rules(enabled_only=True)
        now = _utc_now_iso()

        normalized_metrics: Dict[str, Dict[str, Any]] = {}
        if metrics_by_ticker is not None:
            for raw_ticker, payload in metrics_by_ticker.items():
                if isinstance(payload, dict) and raw_ticker and raw_ticker.strip():
                    normalized_metrics[_normalize_ticker(raw_ticker)] = payload
        elif rules:
            distinct_tickers = sorted({r["ticker"] for r in rules})
            normalized_metrics = self._fetch_live_metrics(distinct_tickers)

        results: List[Dict[str, Any]] = []
        triggered: List[Dict[str, Any]] = []

        with self._connection() as conn:
            for rule in rules:
                ticker = rule["ticker"]
                rule_type = rule["rule_type"]
                threshold = _parse_finite_float(rule["threshold"], reject=False)
                ticker_metrics = _lookup_ticker_metrics(ticker, normalized_metrics)

                if threshold is None or not isinstance(ticker_metrics, dict):
                    results.append(
                        {
                            "rule_id": rule["id"],
                            "ticker": ticker,
                            "rule_type": rule_type,
                            "threshold": threshold,
                            "label": rule["label"],
                            "value": None,
                            "triggered": False,
                            "status": "skipped_missing_metric",
                        }
                    )
                    continue

                key_present, metric_value = _extract_metric(ticker_metrics, rule_type)
                if not key_present:
                    results.append(
                        {
                            "rule_id": rule["id"],
                            "ticker": ticker,
                            "rule_type": rule_type,
                            "threshold": threshold,
                            "label": rule["label"],
                            "value": None,
                            "triggered": False,
                            "status": "skipped_missing_metric",
                        }
                    )
                    continue

                if metric_value is None:
                    results.append(
                        {
                            "rule_id": rule["id"],
                            "ticker": ticker,
                            "rule_type": rule_type,
                            "threshold": threshold,
                            "label": rule["label"],
                            "value": None,
                            "triggered": False,
                            "status": "skipped_invalid_metric",
                        }
                    )
                    continue

                is_triggered = _check_rule_condition(rule_type, metric_value, threshold)
                if is_triggered:
                    conn.execute(
                        """
                        UPDATE local_alert_rules
                        SET last_value = ?, last_triggered_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (metric_value, now, now, rule["id"]),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE local_alert_rules
                        SET last_value = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (metric_value, now, rule["id"]),
                    )

                item = {
                    "rule_id": rule["id"],
                    "ticker": ticker,
                    "rule_type": rule_type,
                    "threshold": threshold,
                    "label": rule["label"],
                    "value": metric_value,
                    "triggered": is_triggered,
                    "status": "triggered" if is_triggered else "ok",
                    "evaluated_at": now,
                }
                results.append(item)
                if is_triggered:
                    triggered.append(item)
            conn.commit()

        return scrub_non_finite(
            {
                "evaluated_at": now,
                "evaluated_count": len(rules),
                "triggered_count": len(triggered),
                "triggered": triggered,
                "results": results,
            }
        )

    # ---- Corporate Filings & Bulk/Block Deals ------------------------------

    def get_corporate_filings(
        self,
        *,
        ticker: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Fetch corporate filings/announcements via bfinance with graceful offline fallback."""
        cap = _clamp_limit(limit)
        bf = self._load_bfinance()
        if bf is None:
            return []

        norm_ticker = _normalize_ticker(ticker) if ticker and ticker.strip() else None
        from app.services.cache_service import get_cache_generation

        generation = get_cache_generation()
        cache_key = ("corporate_filings", norm_ticker or "", cap, id(bf))
        cached = self._feed_cache_get(cache_key)
        if cached is not None:
            return cached

        records: List[Dict[str, Any]] = []

        if norm_ticker is not None:
            try:
                t_obj = bf.Ticker(norm_ticker)
                for attr in ("announcements", "annual_reports", "concalls", "news"):
                    raw_attr = getattr(t_obj, attr, None)
                    if raw_attr is None:
                        continue
                    try:
                        val = raw_attr() if callable(raw_attr) else raw_attr
                    except Exception:
                        continue
                    extracted = _records_from_obj(val)
                    if extracted:
                        for row in extracted:
                            row.setdefault("ticker", norm_ticker)
                            row.setdefault("filing_source", attr)
                        records.extend(extracted)
                        if len(records) >= cap:
                            break
            except Exception as exc:
                logger.warning(
                    "Corporate filings lookup failed for %s: %s",
                    norm_ticker,
                    type(exc).__name__,
                )

        if len(records) < cap:
            try:
                lake_mod = getattr(bf, "lake", None)
                default_lake_fn = getattr(lake_mod, "default_lake", None)
                if callable(default_lake_fn):
                    lake = default_lake_fn()
                    if norm_ticker is not None:
                        for method_name in ("corporate_actions", "annual_reports", "concalls"):
                            method = getattr(lake, method_name, None)
                            if not callable(method):
                                continue
                            try:
                                extracted = _records_from_obj(method(norm_ticker))
                            except Exception:
                                continue
                            for row in extracted:
                                row.setdefault("ticker", norm_ticker)
                                row.setdefault("filing_source", f"lake.{method_name}")
                            records.extend(extracted)
                            if len(records) >= cap:
                                break
                    else:
                        for method_name in ("announcements", "concalls", "insider_trades"):
                            method = getattr(lake, method_name, None)
                            if not callable(method):
                                continue
                            try:
                                extracted = _records_from_obj(method())
                            except Exception:
                                continue
                            for row in extracted:
                                row.setdefault("filing_source", f"lake.{method_name}")
                            records.extend(extracted)
                            if len(records) >= cap:
                                break
            except Exception as exc:
                logger.warning("Lake corporate filings fallback failed: %s", type(exc).__name__)

        result = [scrub_non_finite(item) for item in records[:cap]]
        self._feed_cache_set(cache_key, result, generation=generation)
        return result

    def get_bulk_block_deals(
        self,
        *,
        ticker: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Fetch bulk/block deals via bfinance lake with graceful offline fallback."""
        cap = _clamp_limit(limit)
        bf = self._load_bfinance()
        if bf is None:
            return []

        norm_ticker = _normalize_ticker(ticker) if ticker and ticker.strip() else None
        from app.services.cache_service import get_cache_generation

        generation = get_cache_generation()
        cache_key = ("bulk_block_deals", norm_ticker or "", cap, id(bf))
        cached = self._feed_cache_get(cache_key)
        if cached is not None:
            return cached

        records: List[Dict[str, Any]] = []

        try:
            lake_mod = getattr(bf, "lake", None)
            default_lake_fn = getattr(lake_mod, "default_lake", None)
            if callable(default_lake_fn):
                lake = default_lake_fn()

                # Support both explicit bulk_deals/block_deals hooks and unified LakeClient.deals
                for method_name, deal_type in (
                    ("bulk_deals", "bulk"),
                    ("block_deals", "block"),
                    ("deals", None),
                ):
                    method = getattr(lake, method_name, None)
                    if not callable(method):
                        continue
                    try:
                        raw = method(norm_ticker) if norm_ticker is not None else method()
                    except TypeError:
                        try:
                            raw = method()
                        except Exception:
                            continue
                    except Exception:
                        continue
                    extracted = _records_from_obj(raw)
                    for row in extracted:
                        if deal_type is not None:
                            row.setdefault("deal_type", deal_type)
                        if norm_ticker is not None:
                            row_sym = str(
                                row.get("ticker")
                                or row.get("symbol")
                                or row.get("Symbol")
                                or row.get("SYMBOL")
                                or row.get("nse_symbol")
                                or ""
                            ).upper()
                            if row_sym and _norm_sym(row_sym) != _norm_sym(norm_ticker):
                                continue
                            row.setdefault("ticker", norm_ticker)
                        records.append(row)
                        if len(records) >= cap:
                            break
                    if len(records) >= cap:
                        break
        except Exception as exc:
            logger.warning("Bulk/block deals lookup failed: %s", type(exc).__name__)

        result = [scrub_non_finite(item) for item in records[:cap]]
        self._feed_cache_set(cache_key, result, generation=generation)
        return result

    # ---- Async wrappers for FastAPI routes ---------------------------------

    async def get_corporate_filings_async(
        self,
        *,
        ticker: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        return await asyncio.to_thread(self.get_corporate_filings, ticker=ticker, limit=limit)

    async def get_bulk_block_deals_async(
        self,
        *,
        ticker: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        return await asyncio.to_thread(self.get_bulk_block_deals, ticker=ticker, limit=limit)

    async def evaluate_rules_async(
        self,
        metrics_by_ticker: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        return await asyncio.to_thread(self.evaluate_rules, metrics_by_ticker)


_default_service: Optional[FilingsAlertsService] = None


def get_filings_alerts_service() -> FilingsAlertsService:
    """Return the process-wide FilingsAlertsService singleton."""
    global _default_service
    if _default_service is None:
        _default_service = FilingsAlertsService()
    return _default_service
