"""
Equity Research Service for Indian Equities (NSE/BSE).
Powered by bfinance with 10-13 years audited statements, concall audio MP3s,
dual shareholding trends, custom ratios, and 8-tab Excel financial model exporter.
"""

import asyncio
import math
import os
import tempfile
from typing import Any, Dict, List, Optional
import pandas as pd

import bfinance as bf
from app.services.market_data_gateway import MarketDataGateway
from app.services.cache_service import ProviderUnavailableError, UnknownTickerError
from app.services.data_service import canonical_ticker
from app.utils.logger import setup_logger

logger = setup_logger(__name__)


def _normalize(ticker: str) -> str:
    """Normalize ticker to standard Indian format (.NS default)."""
    return canonical_ticker(ticker)


async def _to_thread(func, *args, **kwargs):
    return await asyncio.to_thread(func, *args, **kwargs)


def _finite_float_or_none(val: Any) -> Optional[float]:
    """Convert a scalar to a finite float, preserving missing/NaN/Inf as None."""
    if val is None or isinstance(val, bool):
        return None
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    try:
        num = float(val)
    except (ValueError, TypeError):
        return None
    return num if math.isfinite(num) else None


def _sanitize_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """Convert NaN/Inf floats in a flat dict to None for safe JSON serialization."""
    cleaned: Dict[str, Any] = {}
    for key, val in record.items():
        if isinstance(val, float) and not math.isfinite(val):
            cleaned[str(key)] = None
        elif val is not None and not isinstance(val, (str, bool, dict, list, tuple)):
            try:
                if pd.isna(val):
                    cleaned[str(key)] = None
                    continue
            except (TypeError, ValueError):
                pass
            cleaned[str(key)] = val
        else:
            cleaned[str(key)] = val
    return cleaned


def _extract_live_peers(ticker_obj: Any) -> List[Dict[str, Any]]:
    """Fetch live Screener peers from ``bf.Ticker.peers`` without failing the profile."""
    try:
        raw_peers = getattr(ticker_obj, "peers", None)
    except Exception as exc:
        logger.debug("Live peers lookup skipped: %s", type(exc).__name__)
        return []

    if raw_peers is None:
        return []
    if isinstance(raw_peers, pd.DataFrame):
        if raw_peers.empty:
            return []
        return [_sanitize_record(row) for row in raw_peers.to_dict(orient="records")]
    if isinstance(raw_peers, (list, tuple)):
        peers_out: List[Dict[str, Any]] = []
        for item in raw_peers:
            if hasattr(item, "model_dump"):
                peers_out.append(_sanitize_record(item.model_dump()))
            elif isinstance(item, dict):
                peers_out.append(_sanitize_record(item))
        return peers_out
    return []


def _extract_swot_summary(ticker_obj: Any) -> Optional[Dict[str, Any]]:
    """Safely extract SWOT summary from bfinance Ticker without failing the profile."""
    raw_swot: Any = None
    try:
        trendlyne_swot = getattr(ticker_obj, "trendlyne_swot", None)
        if callable(trendlyne_swot):
            raw_swot = trendlyne_swot()
        elif trendlyne_swot is not None:
            raw_swot = trendlyne_swot
        if not raw_swot:
            swot_attr = getattr(ticker_obj, "swot", None)
            raw_swot = swot_attr() if callable(swot_attr) else swot_attr
    except Exception as exc:
        logger.debug("SWOT extraction skipped: %s", type(exc).__name__)
        return None

    if not isinstance(raw_swot, dict) or not raw_swot:
        return None

    summary: Dict[str, Any] = {}
    for key, val in raw_swot.items():
        norm_key = str(key).strip().lower()
        if not norm_key:
            continue
        if isinstance(val, pd.DataFrame):
            heading = val.attrs.get("bfinance_trendlyne_swot_heading")
            items: List[str] = []
            if not val.empty:
                for cell in val.iloc[:, 0].tolist():
                    try:
                        if pd.isna(cell):
                            continue
                    except (TypeError, ValueError):
                        pass
                    text = str(cell).strip()
                    if text:
                        items.append(text)
            summary[norm_key] = {
                "heading": str(heading) if heading else norm_key,
                "count": len(items),
                "items": items,
            }
        elif isinstance(val, (list, tuple)):
            items = [str(x).strip() for x in val if x is not None and str(x).strip()]
            summary[norm_key] = {
                "heading": norm_key,
                "count": len(items),
                "items": items,
            }
        elif isinstance(val, dict):
            summary[norm_key] = _sanitize_record(val)
    return summary or None


def _extract_custom_metric(
    custom: Dict[str, Any],
    ticker_obj: Any,
    keys: tuple[str, ...],
    fallback_attr: Optional[str] = None,
    default: Any = None,
) -> Any:
    """Read a metric from `custom_ratios` without re-triggering bf.Ticker properties.

    When `custom` already contains any of `keys` (even with value None or 0),
    return that value directly instead of calling `getattr(ticker_obj, ...)`,
    which on bfinance re-runs the full upstream profile fetch on fallback/omitted fields.
    """
    has_any_key = False
    for k in keys:
        if k in custom:
            has_any_key = True
            val = custom[k]
            if val is not None:
                return val
    if has_any_key:
        return default
    if fallback_attr:
        val = getattr(ticker_obj, fallback_attr, default)
        return default if val is None else val
    return default


class EquityResearchService:
    """Comprehensive equity research and financial modeling engine."""

    def __init__(self):
        pass

    async def get_full_profile(self, ticker: str) -> Dict[str, Any]:
        """
        Fetch 360-degree company profile with 4-level taxonomy, live ratios,
        CAGR growth matrix, qualitative pros/cons, and peer comparison.
        """
        norm_ticker = _normalize(ticker)

        def _fetch():
            t = bf.Ticker(norm_ticker)
            profile = MarketDataGateway.get_profile_sync(norm_ticker, ticker_obj=t, policy="lake_first")
            if getattr(t, "_profile_degraded", False) is True:
                raise ProviderUnavailableError("Profile data temporarily unavailable", provider="bfinance")
            r_check = getattr(profile, "ratios", None) if profile else None
            has_profile_data = bool(
                profile
                and (
                    getattr(profile, "about", None)
                    or getattr(profile, "sector", None)
                    or getattr(r_check, "current_price", None) is not None
                    or getattr(r_check, "market_cap", None) is not None
                    or getattr(r_check, "stock_pe", None) is not None
                )
            )
            if not profile or not profile.name or (getattr(profile, "company_id", None) == 0 and not has_profile_data):
                raise UnknownTickerError(f"No equity profile found for {ticker}", provider="bfinance")

            r = profile.ratios
            info = getattr(t, "info", {}) or {}

            # Piotroski & Graham calculation
            custom_ratios = getattr(t, "custom_ratios", {}) or {}
            piotroski = _extract_custom_metric(
                custom_ratios, t, ("piotroski_score",), "piotroski_score", 0
            )
            graham_num = _extract_custom_metric(
                custom_ratios, t, ("graham_number",), "graham_number", None
            )

            # Stop at None: no price measured is not a price of zero. The
            # trailing `or 0.0` published a fabricated reading the UI would
            # format as Rs 0 (see EquityResearchProfileResponse.current_price,
            # which must be Optional[float] to carry the refusal).
            cmp = r.current_price if r.current_price is not None else info.get("currentPrice")
            graham_upside = None
            if graham_num and cmp and cmp > 0:
                graham_upside = round(((graham_num - cmp) / cmp) * 100, 2)

            ev_cr = _extract_custom_metric(
                custom_ratios, t, ("enterprise_value_cr",), "enterprise_value", None
            )
            ev_ebitda = _extract_custom_metric(
                custom_ratios, t, ("ev_to_ebitda",), "ev_to_ebitda", None
            )
            interest_cov = _extract_custom_metric(
                custom_ratios, t, ("interest_coverage",), "interest_coverage", None
            )
            cfo_pat = _extract_custom_metric(
                custom_ratios, t, ("cfo_to_pat_ratio", "cfo_pat_ratio", "cfo_to_pat"), None, None
            )

            peers_data: List[Dict[str, Any]] = []
            if profile.peers:
                for p in profile.peers:
                    peers_data.append(
                        _sanitize_record(p.model_dump() if hasattr(p, "model_dump") else dict(p))
                    )
            else:
                peers_data = _extract_live_peers(t)

            swot_summary = _extract_swot_summary(t)

            return {
                "symbol": profile.symbol,
                "ticker": norm_ticker.upper(),
                "source": "bfinance",
                "name": profile.name,
                "about": profile.about,
                "website": profile.website,
                "bse_code": profile.bse_code,
                "nse_symbol": profile.nse_symbol or profile.symbol,
                "sector": profile.sector,
                "industry_group": profile.industry_group,
                "industry": profile.industry,
                "sub_industry": profile.sub_industry,
                "indices": profile.indices or [],
                "current_price": cmp,
                "market_cap_cr": r.market_cap if r.market_cap is not None else info.get("marketCapInCr"),
                "high_52w": r.high_52w if r.high_52w is not None else info.get("fiftyTwoWeekHigh"),
                "low_52w": r.low_52w if r.low_52w is not None else info.get("fiftyTwoWeekLow"),
                "stock_pe": r.stock_pe if r.stock_pe is not None else info.get("trailingPE"),
                "book_value": r.book_value if r.book_value is not None else info.get("bookValue"),
                "dividend_yield": r.dividend_yield if r.dividend_yield is not None else info.get("dividendYield"),
                "roce": r.roce if r.roce is not None else info.get("returnOnCapitalEmployed"),
                "roe": (
                    r.roe
                    if r.roe is not None
                    else (float(info["returnOnEquity"]) * 100.0 if info.get("returnOnEquity") is not None else None)
                ),
                "face_value": r.face_value,
                "debt_to_equity": r.debt_to_equity if r.debt_to_equity is not None else info.get("debtToEquity"),
                "peg_ratio": r.peg_ratio if r.peg_ratio is not None else info.get("pegRatio"),
                "eps_ttm": r.eps_ttm if r.eps_ttm is not None else info.get("trailingEps"),
                "promoter_holding": _finite_float_or_none(r.promoter_holding),
                "promoter_pledged": _finite_float_or_none(r.promoter_pledged),
                "custom_ratios": {
                    "piotroski_score": piotroski,
                    "graham_number": graham_num,
                    "graham_upside_pct": graham_upside,
                    "enterprise_value_cr": ev_cr,
                    "ev_to_ebitda": ev_ebitda,
                    "interest_coverage": interest_cov,
                    "cfo_to_pat_ratio": cfo_pat,
                },
                "cagrs": profile.cagrs or {},
                "pros": profile.analysis.pros if profile.analysis else [],
                "cons": profile.analysis.cons if profile.analysis else [],
                "peers": peers_data,
                "swot": swot_summary,
                "concall_count": len(profile.concalls),
                "annual_reports": profile.annual_reports or [],
                "credit_ratings": profile.credit_ratings or [],
            }

        try:
            return await _to_thread(_fetch)
        except ValueError:
            raise  # genuine not-found keeps 404 semantics (B-05)
        except Exception as e:
            logger.error("Error getting full profile for %s: %s", ticker, type(e).__name__)
            raise ProviderUnavailableError("Failed to load research profile", provider="bfinance") from e

    async def get_shareholding(self, ticker: str) -> Dict[str, Any]:
        """
        Get 12-quarter quarterly + 11-year annual institutional shareholding trends
        formatted for Recharts visualization.
        """
        norm_ticker = _normalize(ticker)

        def _fetch():
            t = bf.Ticker(norm_ticker)
            profile = MarketDataGateway.get_profile_sync(norm_ticker, ticker_obj=t, policy="lake_first")
            if getattr(t, "_profile_degraded", False) is True:
                raise ProviderUnavailableError("Shareholding data temporarily unavailable", provider="bfinance")
            if not profile:
                raise UnknownTickerError(f"No shareholding data for {ticker}", provider="bfinance")

            # Quarterly
            q_df = profile.shareholding.to_dataframe(orient="columns")
            q_series = []
            if not q_df.empty:
                for col in q_df.columns:
                    col_str = str(col)[:10]
                    entry: Dict[str, Any] = {"period": col_str}
                    for idx in q_df.index:
                        val = q_df.loc[idx, col]
                        key = str(idx).replace("+", "").strip().lower().replace(" ", "_")
                        entry[key] = _finite_float_or_none(val)
                    q_series.append(entry)

            # Yearly
            y_df = profile.shareholding_yearly.to_dataframe(orient="columns")
            y_series = []
            if not y_df.empty:
                for col in y_df.columns:
                    col_str = str(col)[:10]
                    entry = {"period": col_str}
                    for idx in y_df.index:
                        val = y_df.loc[idx, col]
                        key = str(idx).replace("+", "").strip().lower().replace(" ", "_")
                        entry[key] = _finite_float_or_none(val)
                    y_series.append(entry)

            return {
                "ticker": norm_ticker.upper(),
                "source": "bfinance",
                "quarterly": {
                    "periods": [str(c)[:10] for c in q_df.columns] if not q_df.empty else [],
                    "rows": profile.shareholding.rows,
                    "chart_series": q_series,
                },
                "yearly": {
                    "periods": [str(c)[:10] for c in y_df.columns] if not y_df.empty else [],
                    "rows": profile.shareholding_yearly.rows,
                    "chart_series": y_series,
                },
            }

        try:
            return await _to_thread(_fetch)
        except ValueError:
            raise  # genuine not-found keeps 404 semantics (B-05)
        except Exception as e:
            logger.error("Error fetching shareholding for %s: %s", ticker, type(e).__name__)
            raise ProviderUnavailableError("Failed to load shareholding", provider="bfinance") from e

    async def get_concalls(self, ticker: str) -> List[Dict[str, Any]]:
        """
        Fetch 40+ conference calls with BSE transcript PDFs, PPT links, and streamable audio MP3 links.
        """
        norm_ticker = _normalize(ticker)

        def _fetch():
            t = bf.Ticker(norm_ticker)
            profile = MarketDataGateway.get_profile_sync(norm_ticker, ticker_obj=t, policy="lake_first")
            if getattr(t, "_profile_degraded", False) is True:
                raise ProviderUnavailableError("Failed to load concalls", provider="bfinance")
            if not profile or not profile.concalls:
                return []
            return [c.model_dump() if hasattr(c, "model_dump") else dict(c) for c in profile.concalls]

        try:
            return await _to_thread(_fetch)
        except Exception as e:
            # Upstream outage must not masquerade as "no concalls" (B-11).
            logger.error("Error fetching concalls for %s: %s", ticker, type(e).__name__)
            raise ProviderUnavailableError("Failed to load concalls", provider="bfinance") from e

    async def get_custom_ratios(self, ticker: str) -> Dict[str, Any]:
        """
        Fetch comprehensive forensic & valuation ratios: Piotroski, Graham Number,
        EV/EBITDA, Interest Coverage, CFO/PAT, and historical operating metrics.
        """
        norm_ticker = _normalize(ticker)

        def _fetch():
            t = bf.Ticker(norm_ticker)
            profile = MarketDataGateway.get_profile_sync(norm_ticker, ticker_obj=t, policy="lake_first")
            if getattr(t, "_profile_degraded", False) is True:
                raise ProviderUnavailableError("Custom ratios data temporarily unavailable", provider="bfinance")
            if not profile:
                raise UnknownTickerError(f"No profile for {ticker}", provider="bfinance")

            custom = getattr(t, "custom_ratios", {}) or {}
            rh_df = profile.ratios_history.to_dataframe(orient="columns")

            cmp = profile.ratios.current_price
            graham = custom.get("graham_number")
            graham_upside = None
            # `cmp is not None` is load-bearing, not defensive: cmp is None when
            # the price is unmeasured, and `None > 0` raises TypeError, which the
            # handler below would turn into a 503.
            if graham and cmp is not None and cmp > 0:
                graham_upside = round(((graham - cmp) / cmp) * 100, 2)

            return {
                "ticker": norm_ticker.upper(),
                "source": "bfinance",
                "piotroski_score": _extract_custom_metric(
                    custom, t, ("piotroski_score",), "piotroski_score", 0
                ),
                "graham_number": graham,
                "graham_upside_pct": graham_upside,
                "enterprise_value_cr": _extract_custom_metric(
                    custom, t, ("enterprise_value_cr",), "enterprise_value", None
                ),
                "ev_to_ebitda": _extract_custom_metric(
                    custom, t, ("ev_to_ebitda",), "ev_to_ebitda", None
                ),
                "interest_coverage": _extract_custom_metric(
                    custom, t, ("interest_coverage",), "interest_coverage", None
                ),
                "cfo_to_pat_ratio": _extract_custom_metric(
                    custom, t, ("cfo_to_pat_ratio", "cfo_pat_ratio", "cfo_to_pat"), None, None
                ),
                "current_price": cmp,
                "ratios_history": {
                    "periods": [str(c)[:10] for c in rh_df.columns] if not rh_df.empty else [],
                    "rows": profile.ratios_history.rows,
                },
            }

        try:
            return await _to_thread(_fetch)
        except ValueError:
            raise  # genuine not-found keeps 404 semantics (B-05)
        except Exception as e:
            logger.error("Error fetching custom ratios for %s: %s", ticker, type(e).__name__)
            raise ProviderUnavailableError("Failed to compute custom ratios", provider="bfinance") from e

    async def export_excel_model(self, ticker: str) -> bytes:
        """
        Generate 8-tab Excel financial model workbook (.xlsx) as bytes for download.
        """
        norm_ticker = _normalize(ticker)

        def _generate() -> bytes:
            t = bf.Ticker(norm_ticker)
            profile = MarketDataGateway.get_profile_sync(norm_ticker, ticker_obj=t, policy="lake_first")
            if getattr(t, "_profile_degraded", False) is True:
                raise ProviderUnavailableError("Profile data temporarily unavailable", provider="bfinance")
            if not profile or not profile.name or (getattr(profile, "company_id", None) == 0 and not getattr(profile, "about", None) and not getattr(profile, "sector", None)):
                raise UnknownTickerError(f"Cannot generate financial model for {ticker}", provider="bfinance")

            with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
                tmp_path = tmp.name

            try:
                from bfinance.utils.excel import FinancialModelExcelExporter
                FinancialModelExcelExporter.export(profile, tmp_path)
                with open(tmp_path, "rb") as f:
                    content = f.read()
                return content
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass

        try:
            return await _to_thread(_generate)
        except ValueError:
            raise  # genuine not-found keeps 404 semantics (B-05)
        except Exception as e:
            logger.error("Error generating Excel model for %s: %s", ticker, type(e).__name__)
            raise ProviderUnavailableError("Failed to export Excel model", provider="bfinance") from e


_equity_research_service: Optional[EquityResearchService] = None


def get_equity_research_service() -> EquityResearchService:
    global _equity_research_service
    if _equity_research_service is None:
        _equity_research_service = EquityResearchService()
    return _equity_research_service
