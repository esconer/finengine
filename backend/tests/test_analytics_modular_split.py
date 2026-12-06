"""Verification tests for BM-ANALYTICS-RUST-SPLIT:
1. Modular FastAPI sub-router split under `app.api.analytics_routes`.
2. Rust-accelerated `rust_accel` kernel wiring in `app.services.analytics_engine`.
"""

from __future__ import annotations

import math
from pathlib import Path
import numpy as np
import pandas as pd
import pytest

from app.api import analytics, analytics_routes
from app.services import rust_accel
from app.services.analytics_engine import AnalyticsEngine
from main import app


EXPECTED_ANALYTICS_ROUTES = {
    "/api/v1/analytics/backtest": {"post"},
    "/api/v1/analytics/stress-test/correlated-mc": {"post"},
    "/api/v1/analytics/pairs/fast-screen": {"post"},
    "/api/v1/analytics/optimize/hrp-fast": {"post"},
    "/api/v1/analytics/coint": {"get"},
    "/api/v1/analytics/concentration": {"get"},
    "/api/v1/analytics/correlation-stability": {"get"},
    "/api/v1/analytics/delivery-anomalies": {"get"},
    "/api/v1/analytics/factor-exposure": {"get"},
    "/api/v1/analytics/forecast-risk": {"get"},
    "/api/v1/analytics/india-flows": {"get"},
    "/api/v1/analytics/liquidity": {"get"},
    "/api/v1/analytics/liquidity-limits": {"get"},
    "/api/v1/analytics/marginal-trade-impact": {"post"},
    "/api/v1/analytics/monte-carlo": {"post"},
    "/api/v1/analytics/goal-planner": {"post"},
    "/api/v1/analytics/optimize/run": {"post"},
    "/api/v1/analytics/performance-history": {"get"},
    "/api/v1/analytics/realized-risk": {"get"},
    "/api/v1/analytics/regime": {"get"},
    "/api/v1/analytics/risk-contribution": {"get"},
    "/api/v1/analytics/risk-score": {"get"},
    "/api/v1/analytics/stress-test": {"post"},
    "/api/v1/analytics/summary": {"get"},
    "/api/v1/analytics/tail-dependence": {"get"},
    "/api/v1/analytics/tails": {"get"},
    "/api/v1/analytics/tear-sheet": {"get"},
    "/api/v1/analytics/vol-cone": {"get"},
    "/api/v1/analytics/volatility-sizing": {"get"},
}

MOVED_HANDLERS = [
    "get_concentration_metrics",
    "get_liquidity_metrics",
    "get_liquidity_limits",
    "run_stress_test",
    "get_volatility_sizing",
    "get_volatility_cone",
    "get_factor_exposure",
    "get_regime",
    "run_monte_carlo",
    "get_correlation_stability",
    "get_tail_risk_and_copula",
    "get_india_institutional_flows",
    "get_delivery_anomalies",
    "run_optimization",
    "run_backtest",
    "post_marginal_trade_impact",
    "get_risk_contribution",
    "get_cointegration_pairs",
    "get_realized_risk",
    "get_forecast_risk",
    "get_risk_score",
    "get_analytics_summary",
    "get_performance_history",
    "get_tear_sheet",
]


def _collect_router_route_keys(router_obj) -> list[tuple[str, tuple[str, ...]]]:
    """Recursively flatten `(path, sorted_methods)` pairs from an APIRouter."""
    keys: list[tuple[str, tuple[str, ...]]] = []
    for item in router_obj.routes:
        nested = getattr(item, "original_router", None) or getattr(item, "router", None)
        if nested is not None:
            prefix = getattr(item, "prefix", "") or ""
            for sub_path, sub_methods in _collect_router_route_keys(nested):
                keys.append((f"{prefix}{sub_path}", sub_methods))
        elif hasattr(item, "path") and hasattr(item, "methods"):
            methods = tuple(sorted(m.lower() for m in (item.methods or set()) if m.lower() != "head"))
            keys.append((item.path, methods))
    return keys


class TestAnalyticsModularSplit:
    def test_all_analytics_routes_registered_without_duplicates(self):
        schema = app.openapi()
        actual_routes: set[tuple[str, str]] = {
            (method.lower(), path)
            for path, ops in schema["paths"].items()
            if path.startswith("/api/v1/analytics")
            for method in ops.keys()
        }
        expected_routes: set[tuple[str, str]] = {
            (method.lower(), path)
            for path, methods in EXPECTED_ANALYTICS_ROUTES.items()
            for method in methods
        }
        missing = expected_routes - actual_routes
        assert expected_routes.issubset(actual_routes), (
            f"Missing core analytics routes: {sorted(missing)}"
        )

        raw_method_paths: list[tuple[str, str]] = [
            (method, path)
            for path, methods in _collect_router_route_keys(analytics.router)
            for method in methods
        ]
        assert len(raw_method_paths) >= len(expected_routes)
        assert len(raw_method_paths) == len(set(raw_method_paths)), (
            f"Duplicate (method, path) registrations detected: {raw_method_paths}"
        )

    def test_subrouters_and_backwards_compatible_reexports(self):
        for router_name, min_routes in (
            ("concentration_liquidity_router", 2),
            ("stress_volatility_router", 2),
            ("factor_regime_router", 2),
            ("india_market_router", 2),
            ("optimization_backtest_router", 2),
            ("risk_contribution_router", 1),
            ("cointegration_routes_router", 1),
            ("risk_overview_router", 4),
            ("performance_tearsheet_router", 2),
        ):
            assert hasattr(analytics_routes, router_name)
            sub_router = getattr(analytics_routes, router_name)
            assert len(sub_router.routes) >= min_routes

        for handler_name in MOVED_HANDLERS:
            assert hasattr(analytics_routes, handler_name)
            assert hasattr(analytics, handler_name)
            assert getattr(analytics, handler_name) is getattr(analytics_routes, handler_name)



    def test_zero_router_decorators_remain_directly_in_analytics_py(self):
        analytics_src = Path(analytics.__file__).read_text(encoding="utf-8")
        direct_decorators = [
            line.strip()
            for line in analytics_src.splitlines()
            if line.lstrip().startswith("@router.")
        ]
        assert direct_decorators == [], (
            f"Expected 0 @router. decorators in analytics.py, found: {direct_decorators}"
        )


class TestAnalyticsEngineRustWiring:
    @pytest.mark.asyncio
    async def test_concentration_analysis_invokes_rust_kernel(self, monkeypatch):
        calls: list[list[float]] = []
        orig = rust_accel.concentration_hhi_gini

        def spy(weights, *, force_python=False):
            calls.append(list(weights))
            return orig(weights, force_python=force_python)

        monkeypatch.setattr(rust_accel, "concentration_hhi_gini", spy)

        engine = AnalyticsEngine()
        res = await engine.concentration_analysis({"AAPL": 0.5, "MSFT": 0.3, "GOOG": 0.2})

        assert len(calls) == 1
        assert res["herfindahl_index"] == pytest.approx(0.38, abs=1e-4)
        assert res["effective_positions"] == pytest.approx(1.0 / 0.38, abs=0.01)
        assert res["n_holdings"] == 3
        assert math.isfinite(res["gini_coefficient"])
        assert 0.0 <= res["gini_coefficient"] <= 1.0
        expected_div = ((1.0 - 0.38) / (1.0 - 1.0 / 3.0)) * 100.0
        assert res["diversification_score"] == pytest.approx(round(expected_div, 1), abs=1e-6)

    def test_calculate_drawdown_metrics_invokes_rust_kernel(self, monkeypatch):
        calls: list[list[float]] = []
        orig = rust_accel.drawdown_metrics

        def spy(returns, *, force_python=False):
            calls.append(list(returns))
            return orig(returns, force_python=force_python)

        monkeypatch.setattr(rust_accel, "drawdown_metrics", spy)

        engine = AnalyticsEngine()
        series = pd.Series([0.10, -0.20, -0.10, 0.05])
        res = engine._calculate_drawdown_metrics(series)

        assert len(calls) == 1
        # Peak = 1.10; trough = 1.10 * 0.80 * 0.90 = 0.792; dd = (0.792 - 1.10) / 1.10 = -0.28
        assert res["max_drawdown"] == pytest.approx(-0.28, abs=1e-12)
        assert math.isfinite(res["max_drawdown"])

        # All-positive returns -> exact 0.0 (non-negative)
        res_pos = engine._calculate_drawdown_metrics(pd.Series([0.01, 0.02, 0.03]))
        assert res_pos["max_drawdown"] == 0.0

    def test_calculate_risk_metrics_invokes_rust_kernel(self, monkeypatch):
        calls: list[tuple[list[float], float]] = []
        orig = rust_accel.historical_var_cvar

        def spy(returns, confidence=0.95, *, force_python=False):
            calls.append((list(returns), float(confidence)))
            return orig(returns, confidence=confidence, force_python=force_python)

        monkeypatch.setattr(rust_accel, "historical_var_cvar", spy)

        engine = AnalyticsEngine()
        rng = np.random.default_rng(42)
        series = pd.Series(rng.normal(0.0005, 0.015, size=250))
        res = engine._calculate_risk_metrics(series)

        assert len(calls) == 1
        assert calls[0][1] == pytest.approx(0.95)
        expected_var = float(np.percentile(series, 5))
        expected_cvar = float(series[series <= expected_var].mean())
        assert res["var_95"] == pytest.approx(expected_var, abs=1e-12)
        assert res["cvar_95"] == pytest.approx(expected_cvar, abs=1e-12)

        # NaN returns still trigger explicit refusal
        nan_res = engine._calculate_risk_metrics(pd.Series([0.01, float("nan"), -0.02]))
        assert nan_res == {"var_95": None, "cvar_95": None}

    def test_ewma_forecast_invokes_rust_kernel(self, monkeypatch):
        calls: list[tuple[list[float], float]] = []
        orig = rust_accel.ewma_volatility_series

        def spy(returns, lambda_decay=0.94, *, force_python=False):
            calls.append((list(returns), float(lambda_decay)))
            return orig(returns, lambda_decay=lambda_decay, force_python=force_python)

        monkeypatch.setattr(rust_accel, "ewma_volatility_series", spy)

        engine = AnalyticsEngine()
        rng = np.random.default_rng(7)
        series = pd.Series(rng.normal(0.0003, 0.012, size=120))
        res = engine._ewma_forecast(series, horizon=5)

        assert len(calls) == 1
        assert calls[0][1] == pytest.approx(0.94)
        assert res["model"] == "EWMA"
        assert res["horizon"] == 5
        assert math.isfinite(res["volatility_forecast"])
        assert math.isfinite(res["raw_volatility_forecast"])
        assert math.isfinite(res["var_forecast"])
        assert math.isfinite(res["cvar_forecast"])
        assert res["cvar_forecast"] <= res["var_forecast"] <= 0.0
