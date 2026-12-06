"""India market microstructure, NSE ingestion, and measured liquidity services."""

import asyncio
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from sqlalchemy import and_, desc, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import NSEBhavcopy, NSEInstitutionalFlow, PortfolioPosition
from app.services.cache_service import (
    ProviderInvalidInputError,
    ProviderUnavailableError,
    cache_generation_is_current,
    get_cache_generation,
)
from app.services.data_service import SessionDbLock, session_db_lock
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

DATA_NSE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "nse")

# These are the fields that cannot be inferred safely from a bhavcopy row.
BHAV_REQUIRED_FIELDS = (
    "symbol", "open", "high", "low", "close", "prev_close",
    "avg_price", "ttl_trd_qnty", "turnover_lacs", "no_of_trades",
)

# Measured ADV window.  It is a fixed measurement basis, not a request knob:
# the public export must name the lookback it actually used instead of letting
# a consumer assume it matches the section's requested window.
LIQUIDITY_ADV_LOOKBACK_SESSIONS = 30


def compute_amihud_illiquidity(returns: pd.Series, rupee_volume: pd.Series) -> Optional[float]:
    """Return measured Amihud illiquidity, or ``None`` without valid history."""
    if returns is None or rupee_volume is None or returns.empty or rupee_volume.empty:
        return None
    aligned = pd.concat(
        [pd.to_numeric(returns, errors="coerce"), pd.to_numeric(rupee_volume, errors="coerce")],
        axis=1,
    ).dropna()
    if aligned.empty:
        return None
    aligned.columns = ["return", "rupee_volume"]
    valid = aligned[(aligned["rupee_volume"] > 0) & np.isfinite(aligned["return"])]
    if valid.empty:
        return None
    ratio = valid["return"].abs() / valid["rupee_volume"] * 1e6
    ratio = ratio[np.isfinite(ratio)]
    return float(ratio.mean()) if not ratio.empty else None


def compute_days_to_liquidate(
    position_value: float, adv_value: float, participation_rate: float = 0.10
) -> Optional[float]:
    """Return measured liquidation days, or ``None`` when ADV is unavailable."""
    if position_value < 0 or adv_value is None or adv_value <= 0 or participation_rate <= 0:
        return None
    if position_value == 0:
        return 0.0
    result = float(position_value / (participation_rate * adv_value))
    return result if math.isfinite(result) else None


def _carries_value_input(position: PortfolioPosition) -> bool:
    """Whether the row supplies any position value at all.

    A transient position can be built with no market value, no quantity and no
    last price -- an ad-hoc ``?tickers=A,B`` request has tickers but no
    positions.  That is UNMEASURED, which is not the same fact as a fully
    exited row whose value is a measured zero, and the two must not publish the
    same number: the first has nothing to compute from, the second is worth
    nothing.  Persisted rows always carry a value (``quantity`` is NOT NULL), so
    this only fires for rows that were never given one.
    """
    return any(
        getattr(position, attribute, None) is not None
        for attribute in ("market_value", "quantity", "last_price")
    )


def _naive_date(value: datetime) -> datetime:
    return datetime(value.year, value.month, value.day)


def _finite_number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _normalize_flow_category(raw: Any) -> Optional[str]:
    text = str(raw or "").upper().strip()
    if not text:
        return None
    if "DII" in text:
        return "DII"
    if "FII" in text or "FPI" in text:
        return "FII"
    return None


def _extract_row_date(idx: Any, row: pd.Series) -> Optional[str]:
    candidates = [idx]
    for col in ("Date", "date", "TradeDate", "trade_date", "Month", "month"):
        if col in row.index:
            candidates.append(row[col])
    for cand in candidates:
        if cand is None or isinstance(cand, (int, np.integer)):
            continue
        ts = pd.to_datetime(cand, errors="coerce")
        if pd.notna(ts):
            return ts.strftime("%Y-%m-%d")
    return None


def _get_bfinance_lake() -> Any:
    """Return bfinance default_lake() client, or None if unavailable."""
    try:
        from bfinance.lake import default_lake
        return default_lake()
    except Exception as exc:
        logger.debug("bfinance Lake unavailable: %s", type(exc).__name__)
        return None


def _fetch_lake_fii_dii_flows(lookback_days: int) -> List[Dict[str, Any]]:
    """Fetch daily cash FII/DII net flows (Rs Cr) from bfinance Lake gracefully."""
    lake = _get_bfinance_lake()
    if lake is None or not callable(getattr(lake, "fii_dii_flows", None)):
        return []
    try:
        df = lake.fii_dii_flows()
    except Exception as exc:
        logger.debug("Lake fii_dii_flows fetch skipped: %s", type(exc).__name__)
        return []
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return []

    cat_col = next((c for c in ("category", "Category", "CATEGORY") if c in df.columns), None)
    net_col = next(
        (
            c
            for c in ("netValue", "net_value", "NetValue", "net_value_crores", "Net_Cr", "net", "Net")
            if c in df.columns
        ),
        None,
    )
    fii_wide_col = next(
        (c for c in ("fii_net_crores", "fii_net", "FII_Net", "FII_Net_Cr", "fii_fpi_net") if c in df.columns),
        None,
    )
    dii_wide_col = next(
        (c for c in ("dii_net_crores", "dii_net", "DII_Net", "DII_Net_Cr") if c in df.columns),
        None,
    )

    date_map: Dict[str, Dict[str, Any]] = {}
    categories_by_day: Dict[str, set[str]] = {}

    for idx, row in df.iterrows():
        day = _extract_row_date(idx, row)
        if not day:
            continue
        item = date_map.setdefault(
            day,
            {
                "date": day,
                "fii_net_crores": None,
                "dii_net_crores": None,
                "total_net_crores": None,
                "available_categories": [],
            },
        )
        cats = categories_by_day.setdefault(day, set())

        if cat_col is not None and net_col is not None:
            cat = _normalize_flow_category(row[cat_col])
            val = _finite_number(row[net_col])
            if cat in {"FII", "DII"} and val is not None:
                cats.add(cat)
                item[f"{cat.lower()}_net_crores"] = round(val, 2)
        else:
            if fii_wide_col is not None:
                fii_val = _finite_number(row[fii_wide_col])
                if fii_val is not None:
                    cats.add("FII")
                    item["fii_net_crores"] = round(fii_val, 2)
            if dii_wide_col is not None:
                dii_val = _finite_number(row[dii_wide_col])
                if dii_val is not None:
                    cats.add("DII")
                    item["dii_net_crores"] = round(dii_val, 2)

        item["available_categories"] = sorted(cats)
        if item["fii_net_crores"] is not None and item["dii_net_crores"] is not None:
            item["total_net_crores"] = round(
                item["fii_net_crores"] + item["dii_net_crores"], 2
            )

    valid_rows = [row for row in date_map.values() if row["available_categories"]]
    valid_rows.sort(key=lambda item: item["date"])
    return valid_rows[-lookback_days:] if lookback_days > 0 else valid_rows


def _fetch_lake_fpi_monthly_flows(limit_months: int = 12) -> List[Dict[str, Any]]:
    """Fetch monthly NSDL FPI net investment flows from bfinance Lake gracefully."""
    lake = _get_bfinance_lake()
    if lake is None or not callable(getattr(lake, "fpi_monthly_flows", None)):
        return []
    try:
        df = lake.fpi_monthly_flows()
    except Exception as exc:
        logger.debug("Lake fpi_monthly_flows fetch skipped: %s", type(exc).__name__)
        return []
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return []

    records: List[Dict[str, Any]] = []
    col_aliases = {
        "equitynet_cr": "equity_net_crores",
        "debtnet_cr": "debt_net_crores",
        "hybridnet_cr": "hybrid_net_crores",
        "totalnet_cr": "total_net_crores",
    }
    for idx, row in df.iterrows():
        day = _extract_row_date(idx, row)
        if not day:
            continue
        entry: Dict[str, Any] = {"date": day, "month": day[:7]}
        has_numeric = False
        for col in df.columns:
            col_lower = str(col).strip().lower()
            if col_lower in {"date", "tradedate", "trade_date", "month"}:
                continue
            key = col_aliases.get(col_lower, col_lower.replace(" ", "_"))
            num = _finite_number(row[col])
            entry[key] = round(num, 2) if num is not None else None
            if num is not None:
                has_numeric = True
        if has_numeric:
            records.append(entry)

    records.sort(key=lambda item: item["date"])
    return records[-limit_months:] if limit_months > 0 else records


class IndiaDataService:
    """Service managing Indian microstructure, NSE archives, and liquidity limits."""

    def __init__(self, db: AsyncSession):
        self.db = db
        # `get_db_session` hands this service the SAME AsyncSession that
        # `DataService` receives, and SQLAlchemy sessions are not
        # concurrency-safe: parallel commits/rollbacks on one session collide.
        # Resolving the gate per session (not per instance) is what makes one
        # service's write exclude the other's -- two instance locks would not.
        self._db_lock: SessionDbLock = session_db_lock(db)
        if not os.path.isdir(DATA_NSE_DIR):
            os.makedirs(DATA_NSE_DIR, exist_ok=True)

    def _normalize_bhav_record(self, record: Dict[str, Any], date_dt: datetime) -> Optional[Dict[str, Any]]:
        missing = [field for field in BHAV_REQUIRED_FIELDS if field not in record or record[field] is None]
        if missing:
            logger.warning("Rejecting bhavcopy row with missing fields: %s", ",".join(missing))
            return None
        symbol = str(record.get("symbol", "")).upper().strip()
        if not symbol:
            return None
        numbers = {field: _finite_number(record.get(field)) for field in BHAV_REQUIRED_FIELDS if field != "symbol"}
        if any(value is None for value in numbers.values()) or any(value < 0 for value in numbers.values()):
            logger.warning("Rejecting non-finite/negative bhavcopy row for %s", symbol)
            return None
        if numbers["high"] < max(numbers["open"], numbers["close"], numbers["low"]):
            return None
        if numbers["low"] > min(numbers["open"], numbers["close"], numbers["high"]):
            return None
        if any(numbers[field] <= 0 for field in ("open", "high", "low", "close")):
            return None
        raw_deliv_qty = record.get("deliv_qty")
        raw_deliv_per = record.get("deliv_per")
        delivery_qty: Optional[int] = None
        delivery_pct: Optional[float] = None
        if raw_deliv_qty is not None:
            qty_num = _finite_number(raw_deliv_qty)
            if qty_num is None or qty_num < 0:
                return None
            delivery_qty = int(qty_num)
        if raw_deliv_per is not None:
            pct_num = _finite_number(raw_deliv_per)
            if pct_num is None or pct_num < 0:
                return None
            delivery_pct = pct_num
        return {
            "symbol": symbol,
            "date": _naive_date(date_dt),
            "series": str(record.get("series") or "EQ"),
            "open": numbers["open"],
            "high": numbers["high"],
            "low": numbers["low"],
            "close": numbers["close"],
            "prev_close": numbers["prev_close"],
            "avg_price": numbers["avg_price"],
            "ttl_trd_qnty": int(numbers["ttl_trd_qnty"]),
            "turnover_lacs": numbers["turnover_lacs"],
            "no_of_trades": int(numbers["no_of_trades"]),
            "deliv_qty": delivery_qty,
            "deliv_per": delivery_pct,
        }

    async def ingest_bhavcopy_records(self, records: List[Dict[str, Any]], date_dt: datetime) -> int:
        """Validate, deduplicate, and upsert bhavcopy rows; invalid rows are quarantined."""
        async with self._db_lock:
            return await self._upsert_bhavcopy_records(records, date_dt)

    async def _upsert_bhavcopy_records(self, records: List[Dict[str, Any]], date_dt: datetime) -> int:
        """Bhavcopy upsert body; the caller must hold `_db_lock`."""
        if not records:
            return 0
        generation = get_cache_generation()
        # Last input row for a symbol is the correction within this payload.
        unique: Dict[str, Dict[str, Any]] = {}
        for record in records:
            normalized = self._normalize_bhav_record(record or {}, date_dt)
            if normalized is None:
                continue
            unique[normalized["symbol"]] = normalized
        if not unique:
            return 0

        existing_result = await self.db.execute(
            select(NSEBhavcopy).where(
                NSEBhavcopy.date == _naive_date(date_dt),
                NSEBhavcopy.symbol.in_(tuple(unique)),
            )
        )
        existing = {row.symbol: row for row in existing_result.scalars().all()}
        changed: List[Dict[str, Any]] = []
        for symbol, values in unique.items():
            prior = existing.get(symbol)
            if prior is not None and all(
                getattr(prior, field) == values[field]
                for field in (
                    "series", "open", "high", "low", "close", "prev_close", "avg_price",
                    "ttl_trd_qnty", "turnover_lacs", "no_of_trades", "deliv_qty", "deliv_per",
                )
            ):
                continue
            changed.append(values)
        if not changed:
            return 0

        stmt = sqlite_insert(NSEBhavcopy.__table__).values(changed)
        stmt = stmt.on_conflict_do_update(
            index_elements=["symbol", "date"],
            set_={
                field: stmt.excluded[field]
                for field in (
                    "series", "open", "high", "low", "close", "prev_close", "avg_price",
                    "ttl_trd_qnty", "turnover_lacs", "no_of_trades", "deliv_qty", "deliv_per",
                )
            },
        )
        try:
            await self.db.execute(stmt)
            if not cache_generation_is_current(generation):
                await self.db.rollback()
                return 0
            await self.db.commit()
            return len(changed)
        except IntegrityError:
            # A race on one natural key must not discard other valid rows.
            await self.db.rollback()
            applied = 0
            for values in changed:
                try:
                    one = sqlite_insert(NSEBhavcopy.__table__).values(**values)
                    one = one.on_conflict_do_update(
                        index_elements=["symbol", "date"],
                        set_={field: one.excluded[field] for field in (
                            "series", "open", "high", "low", "close", "prev_close", "avg_price",
                            "ttl_trd_qnty", "turnover_lacs", "no_of_trades", "deliv_qty", "deliv_per",
                        )},
                    )
                    await self.db.execute(one)
                    await self.db.commit()
                    applied += 1
                except IntegrityError:
                    await self.db.rollback()
            return applied
        except Exception as exc:
            await self.db.rollback()
            raise ProviderUnavailableError("Bhavcopy persistence failed", provider="india_data") from exc

    async def ingest_institutional_flow(
        self, date_dt: datetime, category: str, buy_crores: float, sell_crores: float
    ) -> bool:
        """Upsert one FII/DII flow row, including same-day corrections."""
        async with self._db_lock:
            return await self._upsert_institutional_flow(date_dt, category, buy_crores, sell_crores)

    async def _upsert_institutional_flow(
        self, date_dt: datetime, category: str, buy_crores: float, sell_crores: float
    ) -> bool:
        """Institutional-flow upsert body; the caller must hold `_db_lock`."""
        if not category or not str(category).strip():
            return False
        category = str(category).upper().strip()
        buy = _finite_number(buy_crores)
        sell = _finite_number(sell_crores)
        if buy is None or sell is None or buy < 0 or sell < 0:
            raise ProviderInvalidInputError("FII/DII values must be finite and non-negative", provider="india_data")
        values = {
            "date": _naive_date(date_dt),
            "category": category,
            "buy_value_crores": buy,
            "sell_value_crores": sell,
            "net_value_crores": buy - sell,
        }
        generation = get_cache_generation()
        stmt = sqlite_insert(NSEInstitutionalFlow.__table__).values(**values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["date", "category"],
            set_={
                "buy_value_crores": stmt.excluded.buy_value_crores,
                "sell_value_crores": stmt.excluded.sell_value_crores,
                "net_value_crores": stmt.excluded.net_value_crores,
            },
        )
        try:
            # Read first for legacy schemas and deterministic correction behavior;
            # the write still uses ON CONFLICT so concurrent inserts are safe.
            prior_result = await self.db.execute(
                select(NSEInstitutionalFlow).where(
                    NSEInstitutionalFlow.date == values["date"],
                    NSEInstitutionalFlow.category == category,
                )
            )
            prior = prior_result.scalar_one_or_none()
            if prior is not None:
                prior.buy_value_crores = buy
                prior.sell_value_crores = sell
                prior.net_value_crores = buy - sell
                if not cache_generation_is_current(generation):
                    await self.db.rollback()
                    return False
                await self.db.commit()
                return True
            await self.db.execute(stmt)
            # A racer may have won between the read and write.  Re-read and
            # apply the correction rather than returning a phantom success.
            winner_result = await self.db.execute(
                select(NSEInstitutionalFlow).where(
                    NSEInstitutionalFlow.date == values["date"],
                    NSEInstitutionalFlow.category == category,
                )
            )
            winner = winner_result.scalar_one_or_none()
            if winner is not None:
                winner.buy_value_crores = buy
                winner.sell_value_crores = sell
                winner.net_value_crores = buy - sell
            if not cache_generation_is_current(generation):
                await self.db.rollback()
                return False
            await self.db.commit()
            return True
        except IntegrityError:
            await self.db.rollback()
            # Compatibility recovery for legacy schemas without the unique index.
            result = await self.db.execute(
                select(NSEInstitutionalFlow).where(
                    NSEInstitutionalFlow.date == values["date"],
                    NSEInstitutionalFlow.category == category,
                )
            )
            record = result.scalar_one_or_none()
            if record is None:
                return False
            record.buy_value_crores = buy
            record.sell_value_crores = sell
            record.net_value_crores = buy - sell
            try:
                await self.db.commit()
                return True
            except Exception:
                await self.db.rollback()
                return False
        except Exception as exc:
            await self.db.rollback()
            raise ProviderUnavailableError("Institutional-flow persistence failed", provider="india_data") from exc

    async def get_institutional_flows(
        self, lookback_days: int = 30, return_metadata: bool = False
    ) -> Any:
        """Return the latest N stored trading sessions, not N calendar days.

        When metadata is requested, report which institutional categories were
        actually stored.  A missing FII/DII leg must not be rendered as a
        measured zero flow.
        """
        async with self._db_lock:
            return await self._read_institutional_flows(lookback_days, return_metadata)

    async def _read_institutional_flows(self, lookback_days: int, return_metadata: bool) -> Any:
        """Institutional-flow read body; the caller must hold `_db_lock`."""
        if not isinstance(lookback_days, int) or isinstance(lookback_days, bool) or lookback_days < 1:
            raise ProviderInvalidInputError("lookback_days must be a positive integer", provider="india_data")
        latest_dates_subq = (
            select(NSEInstitutionalFlow.date)
            .distinct()
            .order_by(desc(NSEInstitutionalFlow.date))
            .limit(lookback_days)
            .subquery()
        )
        result = await self.db.execute(
            select(NSEInstitutionalFlow)
            .where(NSEInstitutionalFlow.date.in_(select(latest_dates_subq.c.date)))
            .order_by(desc(NSEInstitutionalFlow.date))
        )
        flows = result.scalars().all()
        date_map: Dict[str, Dict[str, Any]] = {}
        categories_by_day: Dict[str, set[str]] = {}
        for flow in flows:
            day = flow.date.strftime("%Y-%m-%d")
            if day not in date_map and len(date_map) >= lookback_days:
                break
            item = date_map.setdefault(
                day,
                {
                    "date": day,
                    "fii_net_crores": None,
                    "dii_net_crores": None,
                    "total_net_crores": None,
                    "available_categories": [],
                },
            )
            categories_by_day.setdefault(day, set())
            if flow.category in {"FII", "DII"}:
                categories_by_day[day].add(flow.category)
                item[f"{flow.category.lower()}_net_crores"] = round(flow.net_value_crores, 2)
                item["available_categories"] = sorted(categories_by_day[day])
            if item["fii_net_crores"] is not None and item["dii_net_crores"] is not None:
                item["total_net_crores"] = round(
                    item["fii_net_crores"] + item["dii_net_crores"], 2
                )
        used_sqlite = bool(date_map)
        used_lake = False
        if len(date_map) < lookback_days:
            lake_rows = await asyncio.to_thread(_fetch_lake_fii_dii_flows, lookback_days)
            for lake_row in lake_rows:
                day = lake_row["date"]
                if day not in date_map:
                    date_map[day] = dict(lake_row)
                    categories_by_day[day] = set(lake_row.get("available_categories", []))
                    used_lake = True
                else:
                    existing = date_map[day]
                    cats = categories_by_day.setdefault(day, set())
                    for cat in ("FII", "DII"):
                        field = f"{cat.lower()}_net_crores"
                        if existing.get(field) is None and lake_row.get(field) is not None:
                            existing[field] = lake_row[field]
                            cats.add(cat)
                            used_lake = True
                    existing["available_categories"] = sorted(cats)
                    if (
                        existing.get("fii_net_crores") is not None
                        and existing.get("dii_net_crores") is not None
                    ):
                        existing["total_net_crores"] = round(
                            existing["fii_net_crores"] + existing["dii_net_crores"], 2
                        )

        ordered = sorted(date_map.values(), key=lambda item: item["date"])
        if len(ordered) > lookback_days:
            ordered = ordered[-lookback_days:]
            kept_dates = {item["date"] for item in ordered}
            categories_by_day = {
                day: cats for day, cats in categories_by_day.items() if day in kept_dates
            }

        if not return_metadata:
            return ordered

        monthly_fpi_flows = await asyncio.to_thread(_fetch_lake_fpi_monthly_flows, 12)
        if used_sqlite and used_lake:
            source = "sqlite+bfinance_lake"
        elif used_lake:
            source = "bfinance_lake"
        else:
            source = "sqlite"

        available_categories = sorted({
            category for categories in categories_by_day.values() for category in categories
        })
        missing_categories = sorted({"FII", "DII"} - set(available_categories))
        incomplete_dates = [
            day for day, categories in categories_by_day.items()
            if categories != {"FII", "DII"}
        ]
        if not ordered:
            status = "unavailable"
        elif missing_categories or incomplete_dates:
            status = "partial"
        else:
            status = "available"
        return {
            "flows": ordered,
            "count": len(ordered),
            "as_of": ordered[-1].get("date") if ordered else None,
            "lookback_days": lookback_days,
            "lookback_basis": "stored_trading_sessions",
            "scope": "market_wide",
            "source": source,
            "available_categories": available_categories,
            "missing_categories": missing_categories,
            "incomplete_dates": sorted(incomplete_dates),
            "monthly_fpi_flows": monthly_fpi_flows,
            "data_status": status,
        }

    async def get_monthly_fpi_flows(self, limit_months: int = 12) -> List[Dict[str, Any]]:
        """Return monthly NSDL FPI net investment flows from bfinance Lake gracefully."""
        if not isinstance(limit_months, int) or isinstance(limit_months, bool) or limit_months < 1:
            raise ProviderInvalidInputError("limit_months must be a positive integer", provider="india_data")
        return await asyncio.to_thread(_fetch_lake_fpi_monthly_flows, limit_months)

    async def get_delivery_anomalies(
        self,
        symbols: List[str],
        lookback_days: int = 20,
        sigma_threshold: float = 2.0,
        return_metadata: bool = False,
    ) -> Any:
        async with self._db_lock:
            return await self._read_delivery_anomalies(
                symbols, lookback_days, sigma_threshold, return_metadata
            )

    async def _read_delivery_anomalies(
        self,
        symbols: List[str],
        lookback_days: int,
        sigma_threshold: float,
        return_metadata: bool,
    ) -> Any:
        """Delivery-anomaly read body; the caller must hold `_db_lock`."""
        anomalies = []
        covered_symbols = set()
        latest_date: Optional[str] = None
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=lookback_days * 2)
        clean_symbols = [
            str(symbol).replace(".NS", "").replace(".BO", "").upper().strip()
            for symbol in symbols
        ]
        unique_symbols = list(dict.fromkeys(s for s in clean_symbols if s))
        rows_by_symbol: Dict[str, List[Any]] = {s: [] for s in unique_symbols}
        if unique_symbols:
            result = await self.db.execute(
                select(NSEBhavcopy)
                .where(and_(NSEBhavcopy.symbol.in_(unique_symbols), NSEBhavcopy.date >= cutoff))
                .order_by(NSEBhavcopy.symbol, desc(NSEBhavcopy.date))
            )
            for row in result.scalars().all():
                rows_by_symbol.setdefault(row.symbol, []).append(row)

        for clean_symbol in clean_symbols:
            rows = rows_by_symbol.get(clean_symbol, [])
            if rows:
                row_date = rows[0].date
                row_date_text = row_date.isoformat() if hasattr(row_date, "isoformat") else str(row_date)[:10]
                latest_date = max(latest_date or row_date_text, row_date_text)
            if len(rows) < 3:
                continue
            delivery = [
                val
                for val in (_finite_number(row.deliv_per) for row in rows)
                if val is not None
            ]
            if len(delivery) < 3:
                continue
            current = delivery[0]
            historical = delivery[1: lookback_days + 1]
            mean = float(np.mean(historical))
            std = float(np.std(historical))
            covered_symbols.add(clean_symbol)
            if not math.isfinite(std) or std <= 0:
                continue
            z_score = (current - mean) / std
            is_anomaly = bool(z_score >= sigma_threshold)
            anomalies.append({
                "symbol": clean_symbol,
                "current_delivery_pct": round(current, 2),
                "avg_20d_delivery_pct": round(mean, 2),
                "delivery_std_pct": round(std, 2),
                "z_score": round(z_score, 2),
                "is_anomaly": is_anomaly,
                "signal": "ACCUMULATION_SPIKE" if is_anomaly else "NORMAL",
                "last_price": rows[0].close,
                "turnover_lacs": rows[0].turnover_lacs,
            })
        if return_metadata:
            requested = {str(symbol).replace(".NS", "").replace(".BO", "").upper().strip() for symbol in symbols}
            missing = sorted(requested - covered_symbols)
            return {
                "anomalies": anomalies,
                "count": len(anomalies),
                "requested_symbols": sorted(requested),
                "covered_symbols": sorted(covered_symbols),
                "missing_symbols": missing,
                "lookback_days": lookback_days,
                "sigma_threshold": sigma_threshold,
                "scope": "symbol_scoped",
                "as_of": latest_date,
                "data_status": "available" if requested and not missing else "partial" if covered_symbols else "unavailable",
            }
        return anomalies

    @staticmethod
    def _find_frame(price_history: Dict[str, pd.DataFrame], ticker: str) -> Optional[pd.DataFrame]:
        for key in (ticker, str(ticker).upper(), str(ticker).replace(".NS", ""), str(ticker).replace(".BO", "")):
            frame = price_history.get(key)
            if frame is not None and not frame.empty:
                return frame
        return None

    async def calculate_portfolio_liquidity_limits(
        self,
        positions: List[PortfolioPosition],
        price_history: Dict[str, pd.DataFrame],
        *,
        converted_values: Optional[Dict[str, float]] = None,
        fx_rates: Optional[Dict[str, float]] = None,
        base_currency: str = "INR",
        currency_provenance: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Compute measured ADV/liquidation/Amihud values in one base currency."""
        position_limits: List[Dict[str, Any]] = []
        converted_values = converted_values or {}
        fx_rates = fx_rates or {}
        base_currency = str(base_currency or "INR").upper()
        currency_provenance = currency_provenance or {
            "aggregation": "native_uniform",
            "base_currency": base_currency,
        }

        def position_values(position: PortfolioPosition) -> tuple[float, float, float, str]:
            native_value = float(
                position.market_value
                if position.market_value and position.market_value > 0
                else (position.quantity or 0) * (position.last_price or 0)
            )
            converted_raw = converted_values.get(position.ticker)
            base_value = float(converted_raw) if converted_raw is not None else native_value
            rate = float(fx_rates.get(position.ticker, 1.0) or 1.0)
            ticker = str(position.ticker or "").upper()
            region = str(getattr(position, "region", "") or "").upper()
            native_currency = "INR" if ticker.endswith((".NS", ".BO")) or region in {
                "IN", "IND", "INDIA", "INR"
            } else "USD"
            return native_value, base_value, rate, native_currency

        total_value = sum(
            value
            for value in (position_values(position)[1] for position in positions)
            if math.isfinite(value) and value > 0
        )
        weighted_amihud: Optional[float] = 0.0
        weighted_days_10: Optional[float] = 0.0
        weighted_days_20: Optional[float] = 0.0
        all_available = total_value > 0
        any_available = False

        for position in positions:
            native_value, position_value, fx_rate, native_currency = position_values(position)
            if not math.isfinite(position_value) or position_value <= 0:
                # A row that was never given a value has nothing to report, and
                # must not inherit a placeholder notional through the shared
                # quantity x price fallback: publishing 0.0 would claim a
                # measured zero, and every liquidation figure below would be
                # derived from a number the user never supplied.  A non-finite
                # or negative value is unusable rather than zero, so it is named
                # as unmeasured instead of being rounded into the payload.
                measured = (
                    _carries_value_input(position)
                    and math.isfinite(position_value)
                    and position_value >= 0
                )
                position_limits.append({
                    "ticker": position.ticker,
                    "position_value": round(position_value, 2) if measured else None,
                    "position_value_native": (
                        round(native_value, 2) if measured and math.isfinite(native_value) else None
                    ),
                    "native_currency": native_currency,
                    "base_currency": base_currency,
                    "fx_rate": fx_rate,
                    "weight": 0.0 if measured else None,
                    "adv_30d_shares": None,
                    "adv_30d_rupees": None,
                    "days_to_liquidate_10pct_adv": None,
                    "days_to_liquidate_20pct_adv": None,
                    "amihud_illiquidity": None,
                    "max_sane_position_value": None,
                    "liquidity_tier": "UNAVAILABLE",
                    "is_oversized_vs_adv": None,
                    "position_value_status": "measured" if measured else "unmeasured",
                    "data_status": "unavailable",
                })
                continue
            weight = position_value / total_value if total_value > 0 else (1.0 / len(positions) if positions else 0.0)
            frame = self._find_frame(price_history, position.ticker)
            volume_col = close_col = adj_close_col = None
            if frame is not None:
                volume_col = next((column for column in frame.columns if str(column).lower() == "volume"), None)
                close_col = next((column for column in frame.columns if str(column).lower() == "close"), None)
                adj_close_col = next(
                    (column for column in frame.columns if str(column).lower().replace(" ", "_") == "adj_close"),
                    None,
                )
                if close_col is None:
                    close_col = adj_close_col

            adv_shares = adv_rupees = amihud = days_10 = days_20 = None
            data_status = "unavailable"
            if volume_col and close_col:
                close_series = pd.to_numeric(frame[close_col], errors="coerce")
                volume_series = pd.to_numeric(frame[volume_col], errors="coerce")
                rupee_volume = close_series * volume_series * fx_rate
                measured_volume = volume_series.replace([np.inf, -np.inf], np.nan).dropna()
                measured_rupee = rupee_volume.replace([np.inf, -np.inf], np.nan).dropna()
                if not measured_volume.empty and not measured_rupee.empty:
                    candidate_adv_shares = float(measured_volume.tail(LIQUIDITY_ADV_LOOKBACK_SESSIONS).mean())
                    candidate_adv_rupees = float(measured_rupee.tail(LIQUIDITY_ADV_LOOKBACK_SESSIONS).mean())
                    if candidate_adv_shares > 0 and candidate_adv_rupees > 0:
                        adv_shares = candidate_adv_shares
                        adv_rupees = candidate_adv_rupees
                        return_price_series = close_series
                        if adj_close_col is not None:
                            adj_series = pd.to_numeric(frame[adj_close_col], errors="coerce")
                            if adj_series.replace([np.inf, -np.inf], np.nan).dropna().shape[0] >= 2:
                                return_price_series = adj_series
                        returns = return_price_series.pct_change(fill_method=None).dropna()
                        amihud = compute_amihud_illiquidity(returns, rupee_volume)
                        days_10 = compute_days_to_liquidate(position_value, adv_rupees, 0.10)
                        days_20 = compute_days_to_liquidate(position_value, adv_rupees, 0.20)
                        data_status = "available" if amihud is not None and days_10 is not None else "partial"
            if days_10 is None or adv_rupees is None:
                all_available = False
            else:
                any_available = True
                weighted_days_10 = (weighted_days_10 or 0.0) + weight * days_10
                weighted_days_20 = (weighted_days_20 or 0.0) + weight * (days_20 or 0.0)
            if amihud is not None:
                weighted_amihud = (weighted_amihud or 0.0) + weight * amihud
            else:
                all_available = False

            if days_10 is None or adv_rupees is None:
                tier = "UNAVAILABLE"
                max_position = None
                oversized = None
            else:
                tier = "HIGHLY_LIQUID" if days_10 <= 1 else "MODERATE_LIQUIDITY" if days_10 <= 5 else "ILLIQUID_TAIL"
                max_position = round(adv_rupees * 0.05, 2)
                oversized = bool(position_value > max_position)
            position_limits.append({
                "ticker": position.ticker,
                "position_value": round(position_value, 2),
                "position_value_native": round(native_value, 2),
                "native_currency": native_currency,
                "base_currency": base_currency,
                "fx_rate": fx_rate,
                "weight": round(weight, 4),
                "adv_30d_shares": None if adv_shares is None else round(adv_shares, 0),
                "adv_30d_rupees": None if adv_rupees is None else round(adv_rupees, 2),
                "days_to_liquidate_10pct_adv": None if days_10 is None else round(days_10, 2),
                "days_to_liquidate_20pct_adv": None if days_20 is None else round(days_20, 2),
                "amihud_illiquidity": None if amihud is None else round(amihud, 6),
                "max_sane_position_value": max_position,
                "liquidity_tier": tier,
                "is_oversized_vs_adv": oversized,
                "position_value_status": "measured",
                "data_status": data_status,
            })

        return {
            "portfolio_value": round(total_value, 2),
            "currency": base_currency,
            "base_currency": base_currency,
            "currency_provenance": currency_provenance,
            "adv_lookback_sessions": LIQUIDITY_ADV_LOOKBACK_SESSIONS,
            "adv_participation_rates": [0.10, 0.20],
            "portfolio_weighted_days_to_liquidate_10pct": None if not all_available else round(weighted_days_10 or 0.0, 2),
            "portfolio_weighted_days_to_liquidate_20pct": None if not all_available else round(weighted_days_20 or 0.0, 2),
            "portfolio_amihud_score": None if not all_available else round(weighted_amihud or 0.0, 6),
            "data_status": "available" if all_available else "partial" if any_available else "unavailable",
            "positions": position_limits,
        }
