"""
Indian Income-tax ITR-2 Schedule CG / Schedule 112A export and Section 194
Dividend TDS tracking service.

Local-first, fail-closed implementation:
- Parses Indian Financial Years (April 1 - March 31), e.g. ``"2025-26"``.
- Reuses FIFO realized gains & Sec 112A 31-Jan-2018 FMV grandfathering from
  ``ledger_service`` (auto-wired to ``LakeClient.fmv_2018()``).
- Never fabricates ISINs, 2018 FMVs, or TDS deductions: reports ``None`` and
  explicit warnings when lake reference data is unavailable.
- Computes all 5 statutory Indian ITR-2 Schedule CG advance-tax buckets
  (upto_jun15, jun16_to_sep15, sep16_to_dec15, dec16_to_mar15, mar16_to_mar31).
- Produces RFC-4180 Schedule 112A CSV with OWASP formula-injection protection.
- Rolls up FY DIVIDEND ledger transactions by symbol for Section 194
  (Rs 5,000 per-company threshold -> 10% TDS alert).
"""

from __future__ import annotations

import asyncio
import csv
import io
import math
import re
from collections import defaultdict
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import false, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ledger import PortfolioTransaction
from app.services.ledger_service import (
    _GRANDFATHERING_CUTOFF,
    _INDIAN_LTCG_EXEMPTION_INR,
    _INDIAN_LTCG_EXEMPTION_PRE_BUDGET2024_INR,
    _INDIAN_LTCG_TAX_RATE,
    _INDIAN_LTCG_TAX_RATE_PRE_BUDGET2024,
    _INDIAN_STCG_TAX_RATE,
    _INDIAN_STCG_TAX_RATE_PRE_BUDGET2024,
    _parse_indian_fy,
    generate_indian_tax_report,
    resolve_portfolio_ticker_scope,
)

SEC_194_DIVIDEND_THRESHOLD_PRE_FY2526_INR = 5000.0
SEC_194_DIVIDEND_THRESHOLD_FY2526_INR = 10000.0
SEC_194_DIVIDEND_THRESHOLD_INR = SEC_194_DIVIDEND_THRESHOLD_FY2526_INR
SEC_194_TDS_RATE = 0.10


def sec_194_dividend_threshold_for_fy(start_year: int) -> float:
    """Return Section 194 dividend TDS threshold for Indian FY starting in ``start_year``.

    Finance Act 2025 raised the per-company Sec 194 threshold from Rs 5,000
    (FY <= 2024-25) to Rs 10,000 effective 2025-04-01 (FY >= 2025-26).
    """
    if start_year >= 2025:
        return SEC_194_DIVIDEND_THRESHOLD_FY2526_INR
    return SEC_194_DIVIDEND_THRESHOLD_PRE_FY2526_INR

_ISIN_RE = re.compile(r"^IN[A-Z0-9]{10}$")
_FORMULA_TRIGGER_RE = re.compile(r"^[=+\-@\t\r]")

SCHEDULE_112A_CSV_COLUMNS = (
    "isin",
    "symbol",
    "quantity",
    "buy_date",
    "sell_date",
    "sale_value_inr",
    "cost_of_acquisition_inr",
    "fmv_2018_per_share_inr",
    "effective_cost_inr",
    "ltcg_inr",
)


def _format_fy_short(normalized_fy: str) -> str:
    """Convert 'FY2025-26' -> '2025-26'."""
    text = str(normalized_fy or "").strip().upper()
    return text[2:] if text.startswith("FY") else text


def _advance_tax_bucket_key(disposal_date: date, start_year: int, end_year: int) -> str:
    """Map an Indian FY disposal date to one of the 5 statutory advance-tax buckets."""
    if disposal_date <= date(start_year, 6, 15):
        return "upto_jun15"
    if disposal_date <= date(start_year, 9, 15):
        return "jun16_to_sep15"
    if disposal_date <= date(start_year, 12, 15):
        return "sep16_to_dec15"
    if disposal_date <= date(end_year, 3, 15):
        return "dec16_to_mar15"
    return "mar16_to_mar31"


def _empty_advance_tax_buckets(start_year: int, end_year: int) -> Dict[str, Dict[str, Any]]:
    return {
        "upto_jun15": {
            "period": f"{start_year}-04-01 to {start_year}-06-15",
            "stcg_inr": 0.0,
            "ltcg_inr": 0.0,
        },
        "jun16_to_sep15": {
            "period": f"{start_year}-06-16 to {start_year}-09-15",
            "stcg_inr": 0.0,
            "ltcg_inr": 0.0,
        },
        "sep16_to_dec15": {
            "period": f"{start_year}-09-16 to {start_year}-12-15",
            "stcg_inr": 0.0,
            "ltcg_inr": 0.0,
        },
        "dec16_to_mar15": {
            "period": f"{start_year}-12-16 to {end_year}-03-15",
            "stcg_inr": 0.0,
            "ltcg_inr": 0.0,
        },
        "mar16_to_mar31": {
            "period": f"{end_year}-03-16 to {end_year}-03-31",
            "stcg_inr": 0.0,
            "ltcg_inr": 0.0,
        },
    }


def _resolve_isin_from_lake(symbol: str, *, lake: Any = None) -> Optional[str]:
    """Best-effort lookup of ISIN from symbol or local lake. Returns None if unavailable."""
    cleaned = str(symbol or "").strip().upper()
    if not cleaned:
        return None
    if _ISIN_RE.match(cleaned):
        return cleaned

    client = lake
    if client is None:
        try:
            from bfinance.lake.client import default_lake

            client = default_lake()
        except Exception:
            return None

    base_symbol = cleaned.split(".")[0]

    # Try lake.resolve(symbol).isin first (bfinance LakeClient v3 API)
    resolve_obj_fn = getattr(client, "resolve", None)
    if callable(resolve_obj_fn):
        for candidate_query in (cleaned, base_symbol):
            try:
                ident = resolve_obj_fn(candidate_query)
                isin_attr = getattr(ident, "isin", None)
                if isinstance(isin_attr, str) and _ISIN_RE.match(isin_attr.strip().upper()):
                    return isin_attr.strip().upper()
            except Exception:
                pass

    # Fallback: try lake.resolve_isin if provided by a mock/adapter
    resolve_fn = getattr(client, "resolve_isin", None)
    if callable(resolve_fn):
        try:
            candidate = resolve_fn(base_symbol)
            if isinstance(candidate, str) and _ISIN_RE.match(candidate.strip().upper()):
                return candidate.strip().upper()
        except Exception:
            pass

    # Try sec112a_fmv_2018.parquet directly if lake_dir is exposed
    lake_dir = getattr(client, "lake_dir", None)
    if lake_dir is not None:
        try:
            from pathlib import Path
            import pandas as pd

            fmv_path = Path(lake_dir) / "reference" / "sec112a_fmv_2018.parquet"
            if fmv_path.exists():
                df = pd.read_parquet(fmv_path)
                if "nse_symbol" in df.columns and "isin" in df.columns:
                    matched = df[df["nse_symbol"].astype(str).str.upper() == base_symbol]
                    if not matched.empty:
                        val = str(matched.iloc[0]["isin"] or "").strip().upper()
                        if _ISIN_RE.match(val):
                            return val
        except Exception:
            pass

    return None


def _sanitize_csv_cell(value: Any) -> Any:
    """Protect string cells from OWASP CSV formula injection without corrupting numbers."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            return ""
        return value
    text = str(value)
    if _FORMULA_TRIGGER_RE.match(text):
        return f"'{text}"
    return text


async def generate_itr2_schedule_cg(
    db: AsyncSession,
    portfolio_id: int,
    *,
    fy: str = "2025-26",
    lake: Any = None,
) -> Dict[str, Any]:
    """Generate an Indian ITR-2 Schedule CG & Schedule 112A capital-gains report.

    Parameters
    ----------
    db:
        Async SQLAlchemy session.
    portfolio_id:
        Portfolio identifier.
    fy:
        Indian Financial Year string (e.g. ``"2025-26"`` -> ``2025-04-01`` to ``2026-03-31``).
    lake:
        Optional ``LakeClient`` instance for Sec 112A 31-Jan-2018 FMV & ISIN lookups.
    """
    normalized_fy, start_dt, end_dt = _parse_indian_fy(fy)
    fy_short = _format_fy_short(normalized_fy)
    start_year = start_dt.year
    end_year = end_dt.year

    base_report = await generate_indian_tax_report(
        db=db,
        portfolio_id=str(portfolio_id),
        financial_year=normalized_fy,
        lake=lake,
    )

    disposals: List[Dict[str, Any]] = list(base_report.get("disposals") or [])
    buckets = _empty_advance_tax_buckets(start_year, end_year)
    schedule_112a_rows: List[Dict[str, Any]] = []
    warnings: List[str] = []
    isin_cache: Dict[str, Optional[str]] = {}
    missing_fmv_symbols: set[str] = set()

    stcg_total = 0.0
    ltcg_total = 0.0

    for item in disposals:
        symbol = str(item["ticker"])
        qty = float(item["quantity_disposed"])
        buy_date_str = str(item["acquired_date"])
        sell_date_str = str(item["disposal_date"])
        sell_date_obj = date.fromisoformat(sell_date_str)
        buy_date_obj = date.fromisoformat(buy_date_str)
        term_class = str(item["term_class"]).upper()

        sale_value = round(float(item["proceeds_unit"]) * qty, 2)
        cost_of_acq = round(float(item["actual_cost_unit"]) * qty, 2)
        effective_cost = round(float(item["deemed_cost_unit"]) * qty, 2)
        # Statutory capital gain excludes non-deductible STT (Sec 48 7th proviso);
        # falls back to realized_pnl_net when STT is zero or absent.
        pnl_net = round(float(item.get("taxable_capital_gain", item["realized_pnl_net"])), 2)
        fmv_per_share = item.get("grandfathering_fmv_unit")
        fmv_val = round(float(fmv_per_share), 4) if fmv_per_share is not None else None

        bucket_key = _advance_tax_bucket_key(sell_date_obj, start_year, end_year)

        if term_class == "STCG":
            stcg_total += pnl_net
            buckets[bucket_key]["stcg_inr"] = round(buckets[bucket_key]["stcg_inr"] + pnl_net, 2)
        else:
            ltcg_total += pnl_net
            buckets[bucket_key]["ltcg_inr"] = round(buckets[bucket_key]["ltcg_inr"] + pnl_net, 2)

            if buy_date_obj <= _GRANDFATHERING_CUTOFF and fmv_val is None:
                missing_fmv_symbols.add(symbol)

            if symbol not in isin_cache:
                isin_cache[symbol] = await asyncio.to_thread(
                    _resolve_isin_from_lake, symbol, lake=lake
                )

            schedule_112a_rows.append(
                {
                    "isin": isin_cache[symbol],
                    "symbol": symbol,
                    "quantity": round(qty, 6),
                    "buy_date": buy_date_str,
                    "sell_date": sell_date_str,
                    "sale_value_inr": sale_value,
                    "cost_of_acquisition_inr": cost_of_acq,
                    "fmv_2018_per_share_inr": fmv_val,
                    "effective_cost_inr": effective_cost,
                    "ltcg_inr": pnl_net,
                }
            )

    if missing_fmv_symbols:
        joined = ", ".join(sorted(missing_fmv_symbols))
        warnings.append(
            f"Sec 112A 31-Jan-2018 FMV not found in local data lake for pre-2018 lots: {joined}. "
            "Actual acquisition cost was used; verify FMV before filing ITR-2."
        )

    stcg_total_inr = round(stcg_total, 2)
    ltcg_total_inr = round(ltcg_total, 2)

    by_fy_rows = base_report.get("by_financial_year") or []
    if by_fy_rows:
        fy_row = by_fy_rows[0]
        stcl_setoff_against_ltcg_inr = round(float(fy_row.get("stcl_setoff_against_ltcg_inr", 0.0)), 2)
        ltcg_exemption_inr = round(float(fy_row.get("ltcg_exemption_limit", _INDIAN_LTCG_EXEMPTION_INR)), 2)
        ltcg_exemption_used_inr = round(float(fy_row.get("ltcg_exemption_used", 0.0)), 2)
        taxable_ltcg_inr = round(float(fy_row.get("taxable_ltcg", 0.0)), 2)
        estimated_stcg_tax_inr = round(float(fy_row.get("estimated_stcg_tax", 0.0)), 2)
        estimated_ltcg_tax_inr = round(float(fy_row.get("estimated_ltcg_tax", 0.0)), 2)
    else:
        default_exemption = (
            _INDIAN_LTCG_EXEMPTION_PRE_BUDGET2024_INR
            if start_year < 2024
            else _INDIAN_LTCG_EXEMPTION_INR
        )
        stcl_setoff_against_ltcg_inr = round(
            min(max(0.0, ltcg_total_inr), max(0.0, -stcg_total_inr)), 2
        )
        ltcg_after_setoff = ltcg_total_inr - stcl_setoff_against_ltcg_inr
        ltcg_exemption_inr = round(float(default_exemption), 2)
        ltcg_exemption_used_inr = round(min(max(0.0, ltcg_after_setoff), ltcg_exemption_inr), 2)
        taxable_ltcg_inr = round(max(0.0, ltcg_after_setoff - ltcg_exemption_inr), 2)
        stcg_rate = _INDIAN_STCG_TAX_RATE_PRE_BUDGET2024 if start_year < 2024 else _INDIAN_STCG_TAX_RATE
        ltcg_rate = _INDIAN_LTCG_TAX_RATE_PRE_BUDGET2024 if start_year < 2024 else _INDIAN_LTCG_TAX_RATE
        estimated_stcg_tax_inr = round(max(0.0, stcg_total_inr) * stcg_rate, 2)
        estimated_ltcg_tax_inr = round(taxable_ltcg_inr * ltcg_rate, 2)

    return {
        "fy": fy_short,
        "period_start": start_dt.date().isoformat(),
        "period_end": end_dt.date().isoformat(),
        "portfolio_id": int(portfolio_id),
        "schedule_112a_rows": schedule_112a_rows,
        "stcg_total_inr": stcg_total_inr,
        "ltcg_total_inr": ltcg_total_inr,
        "stcl_setoff_against_ltcg_inr": stcl_setoff_against_ltcg_inr,
        "ltcg_exemption_inr": ltcg_exemption_inr,
        "ltcg_exemption_used_inr": ltcg_exemption_used_inr,
        "taxable_ltcg_inr": taxable_ltcg_inr,
        "estimated_stcg_tax_inr": estimated_stcg_tax_inr,
        "estimated_ltcg_tax_inr": estimated_ltcg_tax_inr,
        "estimated_total_tax_inr": round(estimated_stcg_tax_inr + estimated_ltcg_tax_inr, 2),
        "advance_tax_buckets": buckets,
        "warnings": warnings,
    }


def format_schedule_112a_csv(report: Dict[str, Any]) -> str:
    """Format ITR-2 Schedule 112A rows as RFC-4180 CSV with formula-injection protection."""
    buf = io.StringIO()
    writer = csv.writer(buf, dialect="excel", lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(SCHEDULE_112A_CSV_COLUMNS)

    rows = report.get("schedule_112a_rows") or []
    for row in rows:
        writer.writerow([_sanitize_csv_cell(row.get(col)) for col in SCHEDULE_112A_CSV_COLUMNS])

    return buf.getvalue()


async def compute_dividend_tds_summary(
    db: AsyncSession,
    portfolio_id: int,
    *,
    fy: str = "2025-26",
) -> Dict[str, Any]:
    """Roll up FY DIVIDEND transactions by symbol and flag Indian Sec 194 (> Rs 5,000) TDS.

    Under Section 194 of the Indian Income-tax Act, domestic companies must deduct
    10% TDS when aggregate dividends paid to a resident shareholder exceed
    Rs 5,000 in a financial year.
    """
    normalized_fy, start_dt, end_dt = _parse_indian_fy(fy)
    fy_short = _format_fy_short(normalized_fy)

    ticker_scope = await resolve_portfolio_ticker_scope(db, portfolio_id)

    stmt = (
        select(PortfolioTransaction)
        .where(
            PortfolioTransaction.txn_type == "DIVIDEND",
            PortfolioTransaction.trade_date >= start_dt,
            PortfolioTransaction.trade_date <= end_dt,
        )
        .order_by(PortfolioTransaction.trade_date.asc(), PortfolioTransaction.id.asc())
    )
    if ticker_scope is not None:
        if ticker_scope:
            stmt = stmt.where(PortfolioTransaction.ticker.in_(ticker_scope))
        else:
            stmt = stmt.where(false())
    result = await db.execute(stmt)
    txns = result.scalars().all()

    by_symbol: Dict[str, Tuple[float, int, float]] = defaultdict(lambda: (0.0, 0, 0.0))
    for txn in txns:
        fx = float(txn.fx_rate_to_base) if txn.fx_rate_to_base is not None else 1.0
        qty = float(txn.quantity or 0.0)
        price = float(txn.price or 0.0)
        gross = (qty * price if qty > 0.0 else price) * fx
        recorded_tax = float(txn.taxes or 0.0) * fx
        prev_total, prev_count, prev_tax = by_symbol[txn.ticker]
        by_symbol[txn.ticker] = (prev_total + gross, prev_count + 1, prev_tax + recorded_tax)

    companies: List[Dict[str, Any]] = []
    companies_above_threshold: List[Dict[str, Any]] = []
    warnings: List[str] = []
    grand_total_div = 0.0
    grand_est_tds = 0.0

    threshold_inr = sec_194_dividend_threshold_for_fy(start_dt.year)

    for symbol in sorted(by_symbol.keys()):
        raw_div, payout_count, raw_recorded_tax = by_symbol[symbol]
        div_inr = round(raw_div, 2)
        tds_applicable = div_inr > threshold_inr
        est_tds = round(div_inr * SEC_194_TDS_RATE, 2) if tds_applicable else 0.0

        row = {
            "symbol": symbol,
            "total_dividend_inr": div_inr,
            "tds_applicable": tds_applicable,
            "estimated_tds_inr": est_tds,
            "recorded_tds_inr": round(raw_recorded_tax, 2),
            "payout_count": payout_count,
        }
        companies.append(row)
        grand_total_div += div_inr
        grand_est_tds += est_tds

        if tds_applicable:
            companies_above_threshold.append(row)
            warnings.append(
                f"Sec 194 TDS warning: {symbol} FY {fy_short} dividends of "
                f"Rs {div_inr:,.2f} exceed Rs {threshold_inr:,.0f} threshold; estimated 10% TDS = "
                f"Rs {est_tds:,.2f} (reconcile with Form 26AS / AIS)."
            )

    return {
        "portfolio_id": int(portfolio_id),
        "fy": fy_short,
        "period_start": start_dt.date().isoformat(),
        "period_end": end_dt.date().isoformat(),
        "threshold_inr": threshold_inr,
        "tds_rate_pct": round(SEC_194_TDS_RATE * 100.0, 2),
        "total_dividend_inr": round(grand_total_div, 2),
        "total_estimated_tds_inr": round(grand_est_tds, 2),
        "companies_above_threshold": companies_above_threshold,
        "companies_above_5000_threshold": companies_above_threshold,
        "companies": companies,
        "warnings": warnings,
    }
