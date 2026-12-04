"""
Equity Research Service for Indian Equities (NSE/BSE).
Powered by bfinance with 10-13 years audited statements, concall audio MP3s,
dual shareholding trends, custom ratios, and 8-tab Excel financial model exporter.
"""

import asyncio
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
            if not profile or not profile.name:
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

            peers_data = []
            if profile.peers:
                for p in profile.peers:
                    peers_data.append(p.model_dump())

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
                "promoter_holding": r.promoter_holding,
                "promoter_pledged": r.promoter_pledged,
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
                        try:
                            entry[key] = float(val) if pd.notna(val) else 0.0
                        except (ValueError, TypeError):
                            entry[key] = 0.0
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
                        try:
                            entry[key] = float(val) if pd.notna(val) else 0.0
                        except (ValueError, TypeError):
                            entry[key] = 0.0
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
            if not profile or not profile.concalls:
                return []
            return [c.model_dump() for c in profile.concalls]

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
            if not profile or not profile.name:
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
