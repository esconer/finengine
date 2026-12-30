"""Contract tests for explicit `as_of_semantics` and AMFI AUM `as_of`/`data_status`.

Task T-01:
- Analytics routes must emit `as_of_semantics` (NOT `date_semantics`) so frontend
  `SectionProvenance` renders what the date measures verbatim.
- `GET /api/v1/mutual-funds/aum` must emit `as_of` (from latest record date/month)
  and `data_status` ("available" when non-empty, "empty" when empty).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock, patch

import pytest

from app.api import mutual_funds
from app.api.analytics_routes import india_market

ANALYTICS_ROUTES_DIR = Path(__file__).resolve().parents[1] / "app" / "api" / "analytics_routes"

EXPECTED_ROUTE_SEMANTICS = {
    # Note: performance_tearsheet.py (/tear-sheet) is intentionally excluded here
    # because test_tear_sheet_cpu_offload.py enforces a strict byte-identical
    # pre-offload golden fixture (assert set(payload) == set(golden)).
    "risk_contribution.py": "portfolio_return_series_end",
    "risk_overview.py": "eod_close_series",
    "stress_volatility.py": "eod_close_series",
    "optimization_backtest.py": "portfolio_return_series_end",
    "factor_regime.py": "eod_close_series",
    "india_market.py": "latest_flow_session_date",
}


class TestNoDateSemanticsTypo:
    def test_analytics_routes_never_emit_date_semantics(self):
        for path in sorted(ANALYTICS_ROUTES_DIR.glob("*.py")):
            text = path.read_text(encoding="utf-8")
            assert '"date_semantics"' not in text, f"{path.name} uses date_semantics instead of as_of_semantics"
            assert "'date_semantics'" not in text, f"{path.name} uses date_semantics instead of as_of_semantics"


class TestAnalyticsRoutesAsOfSemanticsContract:
    @pytest.mark.parametrize("filename,expected_token", sorted(EXPECTED_ROUTE_SEMANTICS.items()))
    def test_route_file_declares_expected_as_of_semantics(self, filename: str, expected_token: str):
        text = (ANALYTICS_ROUTES_DIR / filename).read_text(encoding="utf-8")
        assert "as_of_semantics" in text, f"{filename} missing as_of_semantics"
        assert expected_token in text, f"{filename} missing expected token {expected_token!r}"

    def test_stress_volatility_declares_portfolio_return_series_end_for_vol_cone(self):
        text = (ANALYTICS_ROUTES_DIR / "stress_volatility.py").read_text(encoding="utf-8")
        assert "portfolio_return_series_end" in text

    def test_factor_regime_declares_portfolio_return_series_end_for_monte_carlo(self):
        text = (ANALYTICS_ROUTES_DIR / "factor_regime.py").read_text(encoding="utf-8")
        assert "portfolio_return_series_end" in text

    def test_concentration_liquidity_preserves_di2_null_semantics(self):
        text = (ANALYTICS_ROUTES_DIR / "concentration_liquidity.py").read_text(encoding="utf-8")
        assert '"as_of": None' in text
        assert '"as_of_semantics": None' in text


class TestMutualFundAumProvenance:
    @pytest.mark.asyncio
    async def test_aum_returns_as_of_and_available_when_records_present(self):
        records: List[Dict[str, Any]] = [
            {"date": "2026-10-31", "category": "Equity", "aum_cr": 2900000.0},
            {"date": "2026-11-30", "category": "Equity", "aum_cr": 3000000.0},
        ]
        with patch.object(
            mutual_funds.MarketDataGateway,
            "get_amfi_monthly_aum",
            new=AsyncMock(return_value=records),
        ):
            result = await mutual_funds.get_mutual_fund_aum(start=None, end=None, category=None)

        assert result["count"] == 2
        assert result["as_of"] == "2026-11-30"
        assert result["data_status"] == "available"
        assert result["latest"] == records[-1]

    @pytest.mark.asyncio
    async def test_aum_handles_uppercase_date_key(self):
        records: List[Dict[str, Any]] = [{"Date": "2026-09-30", "AUM_Cr": 2500000.0}]
        with patch.object(
            mutual_funds.MarketDataGateway,
            "get_amfi_monthly_aum",
            new=AsyncMock(return_value=records),
        ):
            result = await mutual_funds.get_mutual_fund_aum(start=None, end=None, category=None)

        assert result["as_of"] == "2026-09-30"
        assert result["data_status"] == "available"

    @pytest.mark.asyncio
    async def test_aum_returns_none_as_of_and_empty_status_when_no_records(self):
        with patch.object(
            mutual_funds.MarketDataGateway,
            "get_amfi_monthly_aum",
            new=AsyncMock(return_value=[]),
        ):
            result = await mutual_funds.get_mutual_fund_aum(start=None, end=None, category=None)

        assert result["count"] == 0
        assert result["as_of"] is None
        assert result["data_status"] == "empty"
        assert result["latest"] is None


class TestIndiaMarketProvenance:
    @pytest.mark.asyncio
    async def test_india_flows_emits_as_of_semantics_with_data(self):
        fake_svc = AsyncMock()
        fake_svc.get_institutional_flows = AsyncMock(
            return_value=[{"date": "2026-12-29", "fii_net": 100.0}]
        )
        with patch("app.services.india_data_service.IndiaDataService", return_value=fake_svc):
            result = await india_market.get_india_institutional_flows(lookback_days=30, db=AsyncMock())

        assert result["as_of"] == "2026-12-29"
        assert result["as_of_semantics"] == "latest_flow_session_date"

    @pytest.mark.asyncio
    async def test_delivery_anomalies_emits_none_semantics_when_no_tickers(self):
        with patch.object(india_market._core, "_load_portfolio_tickers", new=AsyncMock(return_value=[])):
            result = await india_market.get_delivery_anomalies(
                tickers=None, lookback_days=20, sigma_threshold=2.0, db=AsyncMock()
            )

        assert result["as_of"] is None
        assert result["as_of_semantics"] is None
