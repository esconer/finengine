"""Mutual Fund X-Ray Service — Look-Through Holdings, Overlap Matrix & Regular-vs-Direct TER Audit.

Computes unified look-through equity exposure across direct stocks and AMFI mutual fund
schemes backed by ``bfinance`` v3 (``LakeClient.mf_holdings``, ``LakeClient.mf_ter``,
and ``MutualFund``). Strictly fail-closed: never fabricates holdings or TER figures when
lake data is missing; records explicit entries in ``warnings`` instead.
"""

from __future__ import annotations

import asyncio
import math
import re
from collections import defaultdict
from typing import Any, Dict, List, Optional, Sequence

import pandas as pd
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import PortfolioPosition

_DEFAULT_PORTFOLIO_ALIASES = frozenset({"default", "primary", "main", "1"})
_AMFI_ISIN_RE = re.compile(r"^INF[A-Z0-9]{9}$")
_EQUITY_ISIN_RE = re.compile(r"^IN[A-EG-Z0-9][A-Z0-9]{9}$")
_SCHEME_CODE_RE = re.compile(r"^\d{5,7}$")


class PortfolioNotFoundError(ValueError):
    """Raised when a requested portfolio_id does not exist in local storage."""


def _safe_float(val: Any) -> Optional[float]:
    """Return a finite float or None."""
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _safe_str(val: Any) -> Optional[str]:
    """Return a trimmed non-empty string or None (filtering NaN/None sentinels)."""
    if val is None:
        return None
    if isinstance(val, float) and math.isnan(val):
        return None
    text = str(val).strip()
    if not text or text.upper() in {"NAN", "NONE", "NAT", "NULL"}:
        return None
    return text


def _normalize_scheme_code(val: Any) -> Optional[str]:
    text = _safe_str(val)
    if not text:
        return None
    cleaned = re.sub(r"\.0$", "", text).strip()
    return cleaned or None


def _normalize_isin(val: Any) -> Optional[str]:
    text = _safe_str(val)
    if not text:
        return None
    return text.upper()


def _normalize_key_name(val: Any) -> str:
    text = _safe_str(val) or ""
    upper = re.sub(r"\s+", " ", text).strip().upper()
    if upper.endswith((".NS", ".BO")):
        upper = upper[:-3]
    return upper


def _extract_field(obj: Any, *keys: str, default: Any = None) -> Any:
    """Read the first non-None attribute/key from a dict or object."""
    if isinstance(obj, dict):
        for key in keys:
            if key in obj and obj[key] is not None:
                return obj[key]
        return default
    for key in keys:
        val = getattr(obj, key, None)
        if val is not None:
            return val
    return default


def _first_col(df: pd.DataFrame, candidates: Sequence[str]) -> Optional[str]:
    """Return the first matching column name from candidates (case-sensitive then insensitive)."""
    for col in candidates:
        if col in df.columns:
            return col
    lower_map = {str(c).lower(): c for c in df.columns}
    for col in candidates:
        found = lower_map.get(col.lower())
        if found is not None:
            return found
    return None


def _resolve_lake(lake: Any = None) -> Any:
    if lake is not None:
        return lake
    try:
        from bfinance.lake.client import default_lake

        return default_lake()
    except Exception:  # noqa: BLE001
        return None


def _lookup_ter_row(
    lake: Any,
    scheme_code: Optional[str],
    isin: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Query lake.mf_ter by scheme_code then isin, returning latest normalized TER metadata."""
    if lake is None or not hasattr(lake, "mf_ter"):
        return None

    df = pd.DataFrame()
    for query in (scheme_code, isin):
        if not query:
            continue
        try:
            res = lake.mf_ter(query)
        except Exception:  # noqa: BLE001
            res = pd.DataFrame()
        if isinstance(res, pd.DataFrame) and not res.empty:
            df = res
            break

    if df.empty:
        return None

    work = df.copy()
    dt_col = _first_col(work, ("as_of_date", "date", "Date", "AsOfDate"))
    if dt_col is not None:
        work["_sort_dt"] = pd.to_datetime(work[dt_col], errors="coerce")
        work = work.sort_values("_sort_dt", kind="stable")
    row = work.iloc[-1]

    sc_col = _first_col(work, ("scheme_code", "SchemeCode"))
    name_col = _first_col(work, ("scheme_name", "SchemeName"))
    isin_col = _first_col(work, ("isin_growth", "isin", "ISIN", "scheme_isin"))
    plan_col = _first_col(work, ("plan_type", "PlanType", "plan"))
    reg_col = _first_col(work, ("regular_ter_pct", "regular_ter", "RegularTER"))
    dir_col = _first_col(work, ("direct_ter_pct", "direct_ter", "DirectTER"))
    pair_col = _first_col(work, ("paired_scheme_code", "paired_code", "PairedSchemeCode"))
    spread_col = _first_col(work, ("ter_spread_pct", "ter_spread", "TERSpread"))

    resolved_code = _normalize_scheme_code(row[sc_col]) if sc_col is not None else scheme_code
    scheme_name = _safe_str(row[name_col]) if name_col is not None else None
    resolved_isin = _normalize_isin(row[isin_col]) if isin_col is not None else isin
    plan_type = _safe_str(row[plan_col]) if plan_col is not None else None
    if plan_type is None and scheme_name:
        lower_name = scheme_name.lower()
        if "direct" in lower_name:
            plan_type = "Direct"
        elif "regular" in lower_name:
            plan_type = "Regular"

    regular_ter = _safe_float(row[reg_col]) if reg_col is not None else None
    direct_ter = _safe_float(row[dir_col]) if dir_col is not None else None
    ter_spread = _safe_float(row[spread_col]) if spread_col is not None else None
    if ter_spread is None and regular_ter is not None and direct_ter is not None:
        ter_spread = round(regular_ter - direct_ter, 6)

    paired_code = _normalize_scheme_code(row[pair_col]) if pair_col is not None else None

    return {
        "scheme_code": resolved_code,
        "scheme_name": scheme_name,
        "isin": resolved_isin,
        "plan_type": plan_type,
        "regular_ter_pct": regular_ter,
        "direct_ter_pct": direct_ter,
        "ter_spread_pct": ter_spread,
        "paired_scheme_code": paired_code,
    }


def _lookup_holdings_df(
    lake: Any,
    scheme_code: Optional[str],
    isin: Optional[str],
) -> pd.DataFrame:
    """Query lake.mf_holdings (with MutualFund fallback) for a scheme."""
    if lake is None:
        return pd.DataFrame()

    if hasattr(lake, "mf_holdings"):
        for query in (scheme_code, isin):
            if not query:
                continue
            try:
                res = lake.mf_holdings(query)
            except Exception:  # noqa: BLE001
                res = pd.DataFrame()
            if isinstance(res, pd.DataFrame) and not res.empty:
                return res

    # Fallback via bfinance.mutual_fund.MutualFund for ISIN->scheme_code resolution
    for query in (scheme_code, isin):
        if not query:
            continue
        try:
            from bfinance.mutual_fund import MutualFund

            mf = MutualFund(query, lake=lake)
            res = mf.holdings()
            if isinstance(res, pd.DataFrame) and not res.empty:
                return res
        except Exception:  # noqa: BLE001
            continue

    return pd.DataFrame()


def compute_portfolio_xray(
    direct_equities: List[Dict[str, Any]],
    mutual_funds: List[Dict[str, Any]],
    *,
    lake: Any = None,
    expected_cagr_pct: float = 12.0,
) -> Dict[str, Any]:
    """Compute unified look-through holdings, sector exposure, overlap matrix, and TER audit.

    Parameters
    ----------
    direct_equities:
        List of dicts with keys such as ``isin``, ``symbol``/``ticker``, ``name``,
        ``sector``, and ``value_inr``.
    mutual_funds:
        List of dicts with keys such as ``scheme_code``, ``isin``, ``name``,
        and ``value_inr``.
    lake:
        Optional ``bfinance.lake.LakeClient`` (or compatible duck-typed object with
        ``mf_holdings`` and ``mf_ter``). Defaults to ``bfinance.lake.client.default_lake()``.
    expected_cagr_pct:
        Expected pre-TER annual return percentage used to compute 10-year compounded
        Regular-vs-Direct savings (default ``12.0``).
    """
    cagr_val = _safe_float(expected_cagr_pct)
    if cagr_val is None:
        raise ValueError("expected_cagr_pct must be a finite number")

    resolved_lake = _resolve_lake(lake)
    warnings: List[str] = []

    direct_equity_value_inr = 0.0
    mutual_fund_value_inr = 0.0

    # Keyed by "ISIN:<ISIN>" or "NAME:<NORMALIZED_NAME>"
    merged: Dict[str, Dict[str, Any]] = {}

    def _upsert_holding(
        *,
        isin: Optional[str],
        name: str,
        sector: str,
        direct_add: float,
        mf_add: float,
        source_entry: Dict[str, Any],
        fallback_symbol: Optional[str] = None,
    ) -> None:
        key = f"ISIN:{isin}" if isin else f"NAME:{_normalize_key_name(fallback_symbol or name)}"
        existing = merged.get(key)
        if existing is None:
            merged[key] = {
                "isin": isin,
                "name": name,
                "sector": sector or "Unknown",
                "direct_value_inr": direct_add,
                "mf_value_inr": mf_add,
                "sources": [source_entry],
            }
        else:
            existing["direct_value_inr"] += direct_add
            existing["mf_value_inr"] += mf_add
            if existing["isin"] is None and isin is not None:
                existing["isin"] = isin
            if existing["sector"] in ("", "Unknown") and sector not in ("", "Unknown"):
                existing["sector"] = sector
            existing["sources"].append(source_entry)

    # 1. Process direct equities
    for idx, eq in enumerate(direct_equities or []):
        val = _safe_float(_extract_field(eq, "value_inr", "market_value", "value"))
        if val is None or val < 0:
            warnings.append(f"Skipped direct equity at index {idx} with invalid value_inr.")
            continue

        isin = _normalize_isin(_extract_field(eq, "isin"))
        symbol = _safe_str(_extract_field(eq, "symbol", "ticker"))
        if isin is None and symbol is not None:
            isin = _resolve_equity_isin(symbol, resolved_lake)
        name = _safe_str(_extract_field(eq, "name", "instrument_name")) or symbol or isin or f"Equity-{idx + 1}"
        sector = _safe_str(_extract_field(eq, "sector")) or "Unknown"

        direct_equity_value_inr += val
        if val > 0:
            _upsert_holding(
                isin=isin,
                name=name,
                sector=sector,
                direct_add=val,
                mf_add=0.0,
                source_entry={
                    "type": "direct",
                    "name": name,
                    "symbol": symbol,
                    "value_inr": round(val, 2),
                },
                fallback_symbol=symbol,
            )

    # 2. Process mutual funds (TER audit + holdings look-through + overlap tracking)
    mf_holdings_for_overlap: List[Dict[str, Any]] = []
    ter_schemes: List[Dict[str, Any]] = []
    regular_plan_count = 0
    total_annual_ter_drag_inr = 0.0
    total_10y_compounded_savings_inr = 0.0

    for idx, mf in enumerate(mutual_funds or []):
        val = _safe_float(_extract_field(mf, "value_inr", "market_value", "value"))
        if val is None or val < 0:
            warnings.append(f"Skipped mutual fund at index {idx} with invalid value_inr.")
            continue

        scheme_code = _normalize_scheme_code(_extract_field(mf, "scheme_code"))
        isin = _normalize_isin(_extract_field(mf, "isin"))
        name = _safe_str(_extract_field(mf, "name", "scheme_name"))
        mf_label = name or scheme_code or isin or f"MF-{idx + 1}"
        mf_id = scheme_code or isin or mf_label

        mutual_fund_value_inr += val

        # 2a. TER lookup & audit
        ter_info = _lookup_ter_row(resolved_lake, scheme_code, isin)
        if ter_info is None:
            warnings.append(
                f"No TER metadata found in lake for mutual fund '{mf_label}'."
            )
            ter_schemes.append(
                {
                    "scheme_code": scheme_code,
                    "isin": isin,
                    "scheme_name": name,
                    "value_inr": round(val, 2),
                    "plan_type": None,
                    "regular_ter_pct": None,
                    "direct_ter_pct": None,
                    "ter_spread_pct": None,
                    "paired_scheme_code": None,
                    "annual_drag_inr": None,
                    "ten_year_compounded_savings_inr": None,
                }
            )
            effective_scheme_code = scheme_code
            effective_name = mf_label
        else:
            effective_scheme_code = ter_info["scheme_code"] or scheme_code
            effective_isin = ter_info["isin"] or isin
            effective_name = name or ter_info["scheme_name"] or mf_label
            plan_type = ter_info["plan_type"]
            regular_ter = ter_info["regular_ter_pct"]
            direct_ter = ter_info["direct_ter_pct"]
            ter_spread = ter_info["ter_spread_pct"]
            paired_code = ter_info["paired_scheme_code"]

            is_regular = bool(plan_type and "regular" in plan_type.lower())
            annual_drag: Optional[float] = 0.0
            ten_year_savings: Optional[float] = 0.0

            if is_regular:
                regular_plan_count += 1
                if ter_spread is not None and ter_spread > 0 and val > 0:
                    drag_raw = val * (ter_spread / 100.0)
                    annual_drag = round(drag_raw, 2) if math.isfinite(drag_raw) else 0.0
                    total_annual_ter_drag_inr += drag_raw if math.isfinite(drag_raw) else 0.0

                    if direct_ter is not None and regular_ter is not None:
                        g_direct = 1.0 + (cagr_val - direct_ter) / 100.0
                        g_regular = 1.0 + (cagr_val - regular_ter) / 100.0
                        if g_direct > 0 and g_regular > 0:
                            savings_raw = val * ((g_direct ** 10) - (g_regular ** 10))
                            if math.isfinite(savings_raw) and savings_raw > 0:
                                ten_year_savings = round(savings_raw, 2)
                                total_10y_compounded_savings_inr += savings_raw
                            else:
                                ten_year_savings = 0.0
                        else:
                            ten_year_savings = 0.0
                    else:
                        ten_year_savings = None

            ter_schemes.append(
                {
                    "scheme_code": effective_scheme_code,
                    "isin": effective_isin,
                    "scheme_name": ter_info["scheme_name"] or name,
                    "value_inr": round(val, 2),
                    "plan_type": plan_type,
                    "regular_ter_pct": regular_ter,
                    "direct_ter_pct": direct_ter,
                    "ter_spread_pct": ter_spread,
                    "paired_scheme_code": paired_code,
                    "annual_drag_inr": annual_drag,
                    "ten_year_compounded_savings_inr": ten_year_savings,
                }
            )
            mf_id = effective_scheme_code or effective_isin or mf_id

        # 2b. Holdings lookup & look-through merge
        holdings_df = _lookup_holdings_df(resolved_lake, effective_scheme_code, isin)
        if holdings_df.empty:
            warnings.append(
                f"No holdings data found in lake for mutual fund '{effective_name}'."
            )
            continue

        isin_col = _first_col(holdings_df, ("isin", "ISIN", "instrument_isin"))
        name_col = _first_col(holdings_df, ("instrument_name", "name", "security_name", "holding_name"))
        sector_col = _first_col(holdings_df, ("sector", "industry", "Sector"))
        weight_col = _first_col(holdings_df, ("weight_pct", "weight", "WeightPct"))

        if weight_col is None:
            warnings.append(
                f"Holdings table for mutual fund '{effective_name}' lacks weight_pct column."
            )
            continue

        scheme_isin_weights: Dict[str, float] = defaultdict(float)
        scheme_isin_names: Dict[str, str] = {}

        for _, h_row in holdings_df.iterrows():
            w_pct = _safe_float(h_row[weight_col])
            if w_pct is None or w_pct <= 0:
                continue

            h_isin = _normalize_isin(h_row[isin_col]) if isin_col is not None else None
            h_name = (
                (_safe_str(h_row[name_col]) if name_col is not None else None)
                or h_isin
                or "Unknown"
            )
            h_sector = (
                (_safe_str(h_row[sector_col]) if sector_col is not None else None)
                or "Unknown"
            )

            if h_isin:
                scheme_isin_weights[h_isin] += w_pct
                if h_isin not in scheme_isin_names:
                    scheme_isin_names[h_isin] = h_name

            h_val = (w_pct / 100.0) * val
            if h_val > 0:
                _upsert_holding(
                    isin=h_isin,
                    name=h_name,
                    sector=h_sector,
                    direct_add=0.0,
                    mf_add=h_val,
                    source_entry={
                        "type": "mutual_fund",
                        "scheme_code": effective_scheme_code,
                        "isin": isin,
                        "name": effective_name,
                        "weight_in_fund_pct": round(w_pct, 4),
                        "value_inr": round(h_val, 2),
                    },
                )

        if scheme_isin_weights:
            mf_holdings_for_overlap.append(
                {
                    "id": mf_id,
                    "name": effective_name,
                    "isin_weights": dict(scheme_isin_weights),
                    "isin_names": scheme_isin_names,
                }
            )

    total_value_inr = direct_equity_value_inr + mutual_fund_value_inr

    # 3. Build sorted lookthrough_holdings and sector_exposure
    sector_totals: Dict[str, float] = defaultdict(float)
    lookthrough_raw: List[Dict[str, Any]] = []

    for entry in merged.values():
        entry_total = entry["direct_value_inr"] + entry["mf_value_inr"]
        sector_totals[entry["sector"]] += entry_total
        weight_pct = (
            (entry_total / total_value_inr) * 100.0
            if total_value_inr > 0
            else 0.0
        )
        lookthrough_raw.append(
            {
                "isin": entry["isin"],
                "name": entry["name"],
                "sector": entry["sector"],
                "direct_value_inr": round(entry["direct_value_inr"], 2),
                "mf_value_inr": round(entry["mf_value_inr"], 2),
                "total_value_inr": round(entry_total, 2),
                "total_weight_pct": round(weight_pct, 4),
                "sources": entry["sources"],
                "_sort_val": entry_total,
            }
        )

    lookthrough_raw.sort(key=lambda x: (-x["_sort_val"], x["isin"] or x["name"]))
    lookthrough_holdings = [
        {k: v for k, v in item.items() if k != "_sort_val"}
        for item in lookthrough_raw
    ]

    sector_exposure = [
        {
            "sector": sector,
            "value_inr": round(s_val, 2),
            "weight_pct": round((s_val / total_value_inr) * 100.0, 4) if total_value_inr > 0 else 0.0,
        }
        for sector, s_val in sorted(sector_totals.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    # 4. Build pairwise overlap_matrix across MFs with holdings
    overlap_matrix: List[Dict[str, Any]] = []
    n_mf = len(mf_holdings_for_overlap)
    for i in range(n_mf):
        a = mf_holdings_for_overlap[i]
        w_a = a["isin_weights"]
        for j in range(i + 1, n_mf):
            b = mf_holdings_for_overlap[j]
            w_b = b["isin_weights"]
            shared_isins = sorted(set(w_a.keys()) & set(w_b.keys()))
            common_holdings: List[Dict[str, Any]] = []
            overlap_sum = 0.0
            for shared_isin in shared_isins:
                ov = min(w_a[shared_isin], w_b[shared_isin])
                overlap_sum += ov
                common_holdings.append(
                    {
                        "isin": shared_isin,
                        "name": a["isin_names"].get(shared_isin) or b["isin_names"].get(shared_isin) or shared_isin,
                        "weight_a_pct": round(w_a[shared_isin], 4),
                        "weight_b_pct": round(w_b[shared_isin], 4),
                        "overlap_weight_pct": round(ov, 4),
                    }
                )
            common_holdings.sort(key=lambda x: (-x["overlap_weight_pct"], x["isin"]))
            overlap_matrix.append(
                {
                    "scheme_a": a["id"],
                    "scheme_b": b["id"],
                    "scheme_a_name": a["name"],
                    "scheme_b_name": b["name"],
                    "overlap_pct": round(overlap_sum, 4),
                    "common_holdings": common_holdings,
                }
            )

    return {
        "total_value_inr": round(total_value_inr, 2),
        "direct_equity_value_inr": round(direct_equity_value_inr, 2),
        "mutual_fund_value_inr": round(mutual_fund_value_inr, 2),
        "lookthrough_holdings": lookthrough_holdings,
        "sector_exposure": sector_exposure,
        "overlap_matrix": overlap_matrix,
        "ter_audit": {
            "expected_cagr_pct": round(cagr_val, 4),
            "schemes": ter_schemes,
            "regular_plan_count": regular_plan_count,
            "total_annual_ter_drag_inr": round(total_annual_ter_drag_inr, 2),
            "total_10y_compounded_savings_inr": round(total_10y_compounded_savings_inr, 2),
        },
        "warnings": warnings,
    }


def _resolve_equity_isin(symbol: Optional[str], lake: Any) -> Optional[str]:
    """Best-effort ISIN resolution for a direct equity ticker via ``lake.resolve()``."""
    cleaned = _safe_str(symbol)
    if not cleaned:
        return None
    upper_cleaned = cleaned.upper()
    if _EQUITY_ISIN_RE.match(upper_cleaned):
        return upper_cleaned
    if lake is None:
        return None
    resolve_fn = getattr(lake, "resolve", None)
    if not callable(resolve_fn):
        return None
    candidates = [cleaned]
    if "." in cleaned:
        candidates.append(cleaned.split(".", 1)[0])
    for query in candidates:
        try:
            ident = resolve_fn(query)
            resolved = _normalize_isin(getattr(ident, "isin", None))
            if resolved is not None and _EQUITY_ISIN_RE.match(resolved):
                return resolved
        except Exception:  # noqa: BLE001
            continue
    return None


def _position_value_inr(pos: PortfolioPosition) -> float:
    mv = _safe_float(pos.market_value)
    if mv is not None and mv > 0:
        return mv
    price = _safe_float(pos.last_price)
    qty = _safe_float(pos.quantity)
    if price is not None and price > 0 and qty is not None and qty > 0:
        return price * qty
    return 0.0


def _is_mutual_fund_position(pos: PortfolioPosition) -> bool:
    ticker = (_safe_str(pos.ticker) or "").upper()
    if ticker.startswith("INF"):
        return True
    if _SCHEME_CODE_RE.match(ticker):
        return True
    asset_class = (_safe_str(getattr(pos, "asset_class", None)) or "").lower()
    if asset_class in {"mutual_fund", "mf"}:
        return True
    sector = (_safe_str(pos.sector) or "").lower()
    industry = (_safe_str(pos.industry) or "").lower()
    source = (_safe_str(pos.primary_source) or "").lower()
    return (
        sector in {"mutual_fund", "mutual fund"}
        or industry in {"mutual_fund", "mutual fund"}
        or source in {"amfi", "mutual_fund"}
    )


async def compute_portfolio_id_xray(
    db: AsyncSession,
    portfolio_id: str,
    *,
    lake: Any = None,
    expected_cagr_pct: float = 12.0,
) -> Dict[str, Any]:
    """Compute X-Ray for a saved local SQLite portfolio.

    FinEngine stores local portfolio holdings in ``PortfolioPosition`` (aliased as
    ``default`` / ``primary`` / ``main`` / ``1``). Raises ``PortfolioNotFoundError``
    (a ``ValueError`` subclass) when ``portfolio_id`` does not exist.
    """
    cleaned_id = _safe_str(portfolio_id)
    if not cleaned_id:
        raise PortfolioNotFoundError("Portfolio ID must be non-empty.")

    if cleaned_id.lower() not in _DEFAULT_PORTFOLIO_ALIASES:
        raise PortfolioNotFoundError(f"Portfolio '{cleaned_id}' not found.")

    result = await db.execute(select(PortfolioPosition))
    positions = list(result.scalars().all())

    direct_equities: List[Dict[str, Any]] = []
    mutual_funds: List[Dict[str, Any]] = []
    skipped_unpriced: List[str] = []

    for pos in positions:
        ticker = (_safe_str(pos.ticker) or "").upper()
        val_inr = _position_value_inr(pos)
        if val_inr <= 0:
            if ticker:
                skipped_unpriced.append(ticker)
            continue
        name = _safe_str(pos.custom_name) or ticker
        if _is_mutual_fund_position(pos):
            is_isin = bool(_AMFI_ISIN_RE.match(ticker) or ticker.startswith("INF"))
            mutual_funds.append(
                {
                    "scheme_code": None if is_isin else ticker,
                    "isin": ticker if is_isin else None,
                    "name": name,
                    "value_inr": val_inr,
                }
            )
        else:
            is_eq_isin = bool(_EQUITY_ISIN_RE.match(ticker))
            direct_equities.append(
                {
                    "isin": ticker if is_eq_isin else None,
                    "symbol": None if is_eq_isin else ticker,
                    "name": name,
                    "sector": _safe_str(pos.sector) or "Unknown",
                    "value_inr": val_inr,
                }
            )

    xray = await asyncio.to_thread(
        compute_portfolio_xray,
        direct_equities,
        mutual_funds,
        lake=lake,
        expected_cagr_pct=expected_cagr_pct,
    )
    for unpriced_tk in skipped_unpriced:
        xray["warnings"].append(
            f"Skipped unpriced position '{unpriced_tk}': missing market_value and positive last_price (cost basis not substituted)."
        )
    if not positions:
        xray["warnings"].append(f"Portfolio '{cleaned_id}' has no saved holdings.")
    xray["portfolio_id"] = cleaned_id
    return xray
