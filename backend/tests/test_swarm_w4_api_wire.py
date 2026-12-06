"""Test-First API wiring suite for W4-API-WIRE.

Covers all 4 Wave 3 institutional quant options exposed on FastAPI routes:
1. POST /api/v1/analytics/optimize/run (`cov_estimator`, `view_confidences`)
2. GET  /api/v1/analytics/tail-dependence & /tails (`corr_method`)
3. GET  /api/v1/analytics/vol-cone (`vol_model`, `dist`)
4. POST /api/v1/derivatives/price-american & /price-quantlib
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import analytics as analytics_api
from app.api import derivatives as derivatives_api
from app.services.tail_risk_service import TailRiskService
from app.services.volatility_service import VolatilityService


def _make_sample_returns(n_days: int = 160, seed: int = 101) -> tuple[pd.DataFrame, pd.Series]:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2025-01-01", periods=n_days)
    common = rng.normal(0.0004, 0.012, size=n_days)
    aaa = common + rng.normal(0.0002, 0.008, size=n_days)
    bbb = 0.85 * common + rng.normal(0.0001, 0.009, size=n_days)
    ccc = -0.25 * common + rng.normal(0.0003, 0.011, size=n_days)
    wide = pd.DataFrame({"AAA": aaa, "BBB": bbb, "CCC": ccc}, index=dates)
    port = (wide["AAA"] * 0.4 + wide["BBB"] * 0.35 + wide["CCC"] * 0.25)
    return wide, port


def _build_test_client() -> TestClient:
    app = FastAPI()
    app.include_router(analytics_api.router, prefix="/api/v1/analytics")
    app.include_router(derivatives_api.router, prefix="/api/v1/derivatives")

    async def _fake_db():
        yield object()

    def _fake_data_service():
        return object()

    app.dependency_overrides[analytics_api.get_db_session] = _fake_db
    app.dependency_overrides[analytics_api.get_data_service] = _fake_data_service
    return TestClient(app)


# ---------------------------------------------------------------------------
# 1. Optimizer: cov_estimator + view_confidences
# ---------------------------------------------------------------------------


class TestOptimizerApiWiring:
    def test_optimize_forwards_cov_estimator_and_view_confidences(self, monkeypatch):
        wide, port = _make_sample_returns()
        captured: list[dict] = []
        orig_optimize = analytics_api.optimize

        def spy_optimize(*args, **kwargs):
            captured.append(dict(kwargs))
            return orig_optimize(*args, **kwargs)

        async def fake_resolve(_tickers, _db):
            return ["AAA", "BBB", "CCC"], {"AAA": 0.4, "BBB": 0.35, "CCC": 0.25}

        async def fake_wide(_tickers, _weights, _start, _end, _ds):
            return wide, port, {"model_used_tickers": ["AAA", "BBB", "CCC"]}

        monkeypatch.setattr(analytics_api, "optimize", spy_optimize)
        monkeypatch.setattr(analytics_api, "resolve_allocation", fake_resolve)
        monkeypatch.setattr(analytics_api, "_build_wide_returns", fake_wide)

        client = _build_test_client()

        # Default backward-compatible call
        r_default = client.post("/api/v1/analytics/optimize/run", json={"strategy": "min_vol"})
        assert r_default.status_code == 200, r_default.text
        assert captured[-1]["cov_estimator"] == "sample"
        assert captured[-1]["view_confidences"] is None

        # Ledoit-Wolf shrinkage
        r_lw = client.post(
            "/api/v1/analytics/optimize/run",
            json={"strategy": "min_vol", "cov_estimator": "ledoit_wolf"},
        )
        assert r_lw.status_code == 200, r_lw.text
        assert captured[-1]["cov_estimator"] == "ledoit_wolf"
        assert abs(sum(r_lw.json()["weights"].values()) - 1.0) < 1e-4

        # OAS + Idzorek Black-Litterman view_confidences
        r_bl = client.post(
            "/api/v1/analytics/optimize/run",
            json={
                "strategy": "black_litterman",
                "cov_estimator": "oas",
                "views": {"AAA": 0.14},
                "view_confidences": {"AAA": 0.75},
            },
        )
        assert r_bl.status_code == 200, r_bl.text
        assert captured[-1]["cov_estimator"] == "oas"
        assert captured[-1]["view_confidences"] == {"AAA": 0.75}

    @pytest.mark.parametrize(
        "payload",
        [
            {"strategy": "min_vol", "cov_estimator": "invalid_cov"},
            {"strategy": "black_litterman", "views": {"AAA": 0.1}, "view_confidences": {"AAA": 0.0}},
            {"strategy": "black_litterman", "views": {"AAA": 0.1}, "view_confidences": {"AAA": -0.2}},
            {"strategy": "black_litterman", "views": {"AAA": 0.1}, "view_confidences": {"AAA": 1.5}},
            {"strategy": "black_litterman", "views": {"AAA": 0.1}, "view_confidences": {"AAA": True}},
        ],
    )
    def test_optimize_validation_errors(self, payload):
        client = _build_test_client()
        resp = client.post("/api/v1/analytics/optimize/run", json=payload)
        assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# 2. Tail Dependence Copula: corr_method=pearson|kendall
# ---------------------------------------------------------------------------


class TestTailDependenceApiWiring:
    def test_tail_dependence_forwards_corr_method_and_isolates_cache(self, monkeypatch):
        wide, port = _make_sample_returns()
        analytics_api._TAILS_RESPONSE_CACHE.clear()
        calls: list[str] = []
        orig_matrix = TailRiskService.calculate_tail_dependence_matrix

        def spy_matrix(df, corr_method="pearson"):
            calls.append(corr_method)
            return orig_matrix(df, corr_method=corr_method)

        async def fake_resolve(_tickers, _db):
            return ["AAA", "BBB", "CCC"], {"AAA": 0.4, "BBB": 0.35, "CCC": 0.25}

        async def fake_wide(_tickers, _weights, _start, _end, _ds):
            return wide, port, {"model_used_tickers": ["AAA", "BBB", "CCC"]}

        monkeypatch.setattr(TailRiskService, "calculate_tail_dependence_matrix", staticmethod(spy_matrix))
        monkeypatch.setattr(analytics_api, "resolve_allocation", fake_resolve)
        monkeypatch.setattr(analytics_api, "_build_wide_returns", fake_wide)

        client = _build_test_client()

        r_default = client.get("/api/v1/analytics/tail-dependence")
        assert r_default.status_code == 200, r_default.text
        assert calls[-1] == "pearson"
        assert r_default.json()["corr_method"] == "pearson"

        r_kendall = client.get("/api/v1/analytics/tail-dependence?corr_method=kendall")
        assert r_kendall.status_code == 200, r_kendall.text
        assert calls[-1] == "kendall"
        assert r_kendall.json()["corr_method"] == "kendall"

        # Alias /tails also accepts corr_method=kendall
        r_alias = client.get("/api/v1/analytics/tails?corr_method=kendall")
        assert r_alias.status_code == 200, r_alias.text
        assert r_alias.json()["corr_method"] == "kendall"

    def test_tail_dependence_invalid_corr_method_returns_422(self):
        client = _build_test_client()
        resp = client.get("/api/v1/analytics/tail-dependence?corr_method=spearman")
        assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# 3. Volatility Cone GJR-GARCH / EGARCH & Student-t
# ---------------------------------------------------------------------------


class TestVolatilityConeGarchApiWiring:
    def test_vol_cone_forwards_vol_model_and_dist(self, monkeypatch):
        wide, port = _make_sample_returns(n_days=220, seed=77)
        VolatilityService.clear_garch_cache()
        calls: list[tuple[str, str]] = []
        orig_forecast = VolatilityService.forecast_garch_volatility

        def spy_forecast(returns, *args, vol_model="garch", dist="normal", **kwargs):
            calls.append((vol_model, dist))
            return orig_forecast(returns, *args, vol_model=vol_model, dist=dist, **kwargs)

        async def fake_resolve(_tickers, _db):
            return ["AAA", "BBB", "CCC"], {"AAA": 0.4, "BBB": 0.35, "CCC": 0.25}

        async def fake_wide(_tickers, _weights, _start, _end, _ds):
            return wide, port, {"model_used_tickers": ["AAA", "BBB", "CCC"]}

        monkeypatch.setattr(VolatilityService, "forecast_garch_volatility", staticmethod(spy_forecast))
        monkeypatch.setattr(analytics_api, "resolve_allocation", fake_resolve)
        monkeypatch.setattr(analytics_api, "_build_wide_returns", fake_wide)

        client = _build_test_client()

        # Backward-compatible default
        r_default = client.get("/api/v1/analytics/vol-cone")
        assert r_default.status_code == 200, r_default.text
        data_def = r_default.json()
        assert data_def["garch_forecast"]["vol_model"] == "garch"
        assert data_def["garch_forecast"]["innovation_dist"] == "normal"

        # GJR-GARCH with Student-t innovations
        r_gjr = client.get("/api/v1/analytics/vol-cone?vol_model=gjr_garch&dist=t")
        assert r_gjr.status_code == 200, r_gjr.text
        data_gjr = r_gjr.json()
        assert ("gjr_garch", "t") in calls
        assert data_gjr["garch_forecast"]["vol_model"] == "gjr_garch"
        assert data_gjr["garch_forecast"]["innovation_dist"] == "t"
        assert data_gjr["current_forecast"]["vol_model"] == "gjr_garch"
        assert data_gjr["current_forecast"]["innovation_dist"] == "t"

        # EGARCH with normal innovations
        r_egarch = client.get("/api/v1/analytics/vol-cone?vol_model=egarch&dist=normal")
        assert r_egarch.status_code == 200, r_egarch.text
        assert ("egarch", "normal") in calls
        assert r_egarch.json()["garch_forecast"]["vol_model"] == "egarch"

    @pytest.mark.parametrize(
        "query",
        [
            "vol_model=sv&dist=normal",
            "vol_model=gjr_garch&dist=ged",
        ],
    )
    def test_vol_cone_invalid_params_return_422(self, query):
        client = _build_test_client()
        resp = client.get(f"/api/v1/analytics/vol-cone?{query}")
        assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# 4. QuantLib American & Discrete-Dividend Option Pricing
# ---------------------------------------------------------------------------


class TestDerivativesQuantLibApiWiring:
    def test_price_american_and_quantlib_routes(self):
        client = _build_test_client()

        # American put (early exercise premium > 0 for deep ITM / positive r)
        r_am = client.post(
            "/api/v1/derivatives/price-american",
            json={
                "spot": 100.0,
                "strike": 110.0,
                "time_to_expiry": 1.0,
                "risk_free_rate": 0.06,
                "volatility": 0.25,
                "option_type": "put",
                "dividend_yield": 0.0,
                "exercise_style": "american",
            },
        )
        assert r_am.status_code == 200, r_am.text
        am = r_am.json()
        assert am["exercise_style"] == "american"
        assert am["price"] >= am["european_price"]
        assert am["early_exercise_premium"] >= 0.0
        assert am["delta"] < 0.0

        # Discrete dividends on /price-quantlib alias
        r_div = client.post(
            "/api/v1/derivatives/price-quantlib",
            json={
                "spot": 100.0,
                "strike": 100.0,
                "time_to_expiry": 1.0,
                "risk_free_rate": 0.05,
                "volatility": 0.20,
                "option_type": "call",
                "exercise_style": "american",
                "discrete_dividends": [[0.25, 2.5], [0.75, 2.5]],
            },
        )
        assert r_div.status_code == 200, r_div.text
        div_res = r_div.json()
        assert div_res["exercise_style"] == "american"
        assert div_res["price"] > 0.0

        # European style
        r_eu = client.post(
            "/api/v1/derivatives/price-american",
            json={
                "spot": 100.0,
                "strike": 100.0,
                "time_to_expiry": 0.5,
                "risk_free_rate": 0.05,
                "volatility": 0.20,
                "option_type": "call",
                "exercise_style": "european",
            },
        )
        assert r_eu.status_code == 200, r_eu.text
        assert r_eu.json()["exercise_style"] == "european"
        assert r_eu.json()["early_exercise_premium"] == 0.0

    @pytest.mark.parametrize(
        "payload",
        [
            {
                "spot": -100.0,
                "strike": 100.0,
                "time_to_expiry": 1.0,
                "volatility": 0.2,
                "option_type": "call",
            },
            {
                "spot": 100.0,
                "strike": 100.0,
                "time_to_expiry": 1.0,
                "volatility": 0.2,
                "option_type": "call",
                "exercise_style": "bermudan",
            },
            {
                "spot": 100.0,
                "strike": 100.0,
                "time_to_expiry": 1.0,
                "volatility": 0.2,
                "option_type": "call",
                "discrete_dividends": [[0.0, 2.0]],
            },
            {
                "spot": 100.0,
                "strike": 100.0,
                "time_to_expiry": 1.0,
                "volatility": 0.2,
                "option_type": "call",
                "discrete_dividends": [[0.5, -1.0]],
            },
        ],
    )
    def test_price_american_validation_errors(self, payload):
        client = _build_test_client()
        resp = client.post("/api/v1/derivatives/price-american", json=payload)
        assert resp.status_code == 422, resp.text
