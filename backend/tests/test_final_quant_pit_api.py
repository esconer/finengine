"""Tests for FINAL-QUANT-PIT-API:
1. Point-in-Time (PIT) backtesting fields & `pit_integrity` response on `POST /api/v1/analytics/backtest`.
2. Rust-accelerated quant endpoints:
   - `POST /api/v1/analytics/stress-test/correlated-mc`
   - `POST /api/v1/analytics/pairs/fast-screen`
   - `POST /api/v1/analytics/optimize/hrp-fast`
3. Newly extracted modular sub-routers (`risk_contribution.py`, `cointegration_routes.py`) & re-exports.
4. Bug-hunt fixes: `_core.datetime` clock overrides across `analytics_routes/*` and `value_currency_basis`.
"""

from __future__ import annotations

import json
import math
from datetime import datetime as real_datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.api import analytics, analytics_routes
from app.api.analytics_routes import (
    cointegration_routes,
    factor_regime,
    optimization_backtest,
    risk_contribution,
    stress_volatility,
)
from main import app


@pytest.fixture
def client():
    with TestClient(app) as tc:
        yield tc


def _synthetic_returns_df(n_days: int = 160) -> pd.DataFrame:
    rng = np.random.default_rng(12345)
    dates = pd.bdate_range("2025-01-02", periods=n_days)
    data = {
        "AAA.NS": rng.normal(0.0005, 0.012, size=n_days),
        "BBB.NS": rng.normal(0.0004, 0.015, size=n_days),
        "CCC.NS": rng.normal(0.0003, 0.010, size=n_days),
    }
    return pd.DataFrame(data, index=dates)


class TestPitBacktestApi:
    def test_backtest_backward_compatible_without_pit_fields(self, client, monkeypatch):
        returns_df = _synthetic_returns_df(160)
        captured = {}
        orig_bt = analytics.run_walk_forward_backtest

        async def fake_resolve_allocation(tickers_csv, db):
            return ["AAA.NS", "BBB.NS", "CCC.NS"], {
                "AAA.NS": 0.4,
                "BBB.NS": 0.3,
                "CCC.NS": 0.3,
            }

        async def fake_build_wide_returns(ticker_list, weights, start, end, data_service, **kwargs):
            return returns_df.copy(), returns_df.mean(axis=1), {}

        def spy_backtest(**kwargs):
            captured.update(kwargs)
            return orig_bt(**kwargs)

        monkeypatch.setattr(analytics, "resolve_allocation", fake_resolve_allocation)
        monkeypatch.setattr(analytics, "_build_wide_returns", fake_build_wide_returns)
        monkeypatch.setattr(analytics, "run_walk_forward_backtest", spy_backtest)

        resp = client.post(
            "/api/v1/analytics/backtest",
            json={
                "strategy": "hrp",
                "lookback_days": 40,
                "rebalance_freq_days": 20,
                "history_days": 200,
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert captured["pit_constituents"] is None
        assert captured["filing_lag_days"] == 45
        assert "pit_integrity" in data
        assert data["pit_integrity"]["pit_filtered"] is False
        assert data["pit_integrity"]["filing_lag_days"] == 45
        assert data["pit_integrity"]["excluded_pre_entry_bars"] == 0
        assert data["pit_integrity"]["survivorship_warning"]

    def test_backtest_with_pit_constituents_and_filing_lag_days(self, client, monkeypatch):
        returns_df = _synthetic_returns_df(160)
        entry_date = str(returns_df.index[50].date())
        captured = {}
        orig_bt = analytics.run_walk_forward_backtest

        async def fake_resolve_allocation(tickers_csv, db):
            return ["AAA.NS", "BBB.NS", "CCC.NS"], {
                "AAA.NS": 0.4,
                "BBB.NS": 0.3,
                "CCC.NS": 0.3,
            }

        async def fake_build_wide_returns(ticker_list, weights, start, end, data_service, **kwargs):
            return returns_df.copy(), returns_df.mean(axis=1), {}

        def spy_backtest(**kwargs):
            captured.update(kwargs)
            return orig_bt(**kwargs)

        monkeypatch.setattr(analytics, "resolve_allocation", fake_resolve_allocation)
        monkeypatch.setattr(analytics, "_build_wide_returns", fake_build_wide_returns)
        monkeypatch.setattr(analytics, "run_walk_forward_backtest", spy_backtest)

        pit_map = {
            "AAA.NS": [str(returns_df.index[0].date()), None],
            "BBB.NS": [str(returns_df.index[0].date()), None],
            "CCC.NS": [entry_date, None],
        }
        resp = client.post(
            "/api/v1/analytics/backtest",
            json={
                "strategy": "equal_weight",
                "lookback_days": 40,
                "rebalance_freq_days": 20,
                "history_days": 200,
                "pit_constituents": pit_map,
                "filing_lag_days": 30,
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert captured["pit_constituents"] == pit_map
        assert captured["filing_lag_days"] == 30
        assert data["pit_integrity"]["pit_filtered"] is True
        assert data["pit_integrity"]["filing_lag_days"] == 30
        assert data["pit_integrity"]["excluded_pre_entry_bars"] == 50

    def test_backtest_rejects_negative_filing_lag_days(self, client):
        resp = client.post(
            "/api/v1/analytics/backtest",
            json={"strategy": "hrp", "filing_lag_days": -1},
        )
        assert resp.status_code == 422


class TestRustCorrelatedMcStressEndpoint:
    def test_correlated_mc_stress_success_and_determinism(self, client):
        payload = {
            "weights": [0.5, 0.3, 0.2],
            "mean_returns": [0.0004, 0.0003, 0.0002],
            "cov_matrix": [
                [0.0004, 0.0001, 0.00005],
                [0.0001, 0.0003, 0.00004],
                [0.00005, 0.00004, 0.0002],
            ],
            "n_paths": 1000,
            "horizon_days": 63,
            "seed": 77,
        }
        r1 = client.post("/api/v1/analytics/stress-test/correlated-mc", json=payload)
        r2 = client.post("/api/v1/analytics/stress-test/correlated-mc", json=payload)
        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200
        d1 = r1.json()
        d2 = r2.json()
        assert d1 == d2
        for key in ("p5", "p25", "p50", "p75", "p95", "expected_shortfall_95"):
            assert math.isfinite(d1[key])
        assert d1["expected_shortfall_95"] <= d1["p5"] <= d1["p25"] <= d1["p50"] <= d1["p75"] <= d1["p95"]
        assert d1["n_paths"] == 1000
        assert d1["horizon_days"] == 63
        assert d1["n_assets"] == 3
        assert d1["engine"] == "rust_accel"

    @pytest.mark.parametrize(
        "bad_payload",
        [
            # n_paths below minimum
            {
                "weights": [1.0],
                "mean_returns": [0.0001],
                "cov_matrix": [[0.0002]],
                "n_paths": 50,
                "horizon_days": 21,
            },
            # n_paths above maximum
            {
                "weights": [1.0],
                "mean_returns": [0.0001],
                "cov_matrix": [[0.0002]],
                "n_paths": 100001,
                "horizon_days": 21,
            },
            # horizon_days out of bounds
            {
                "weights": [1.0],
                "mean_returns": [0.0001],
                "cov_matrix": [[0.0002]],
                "n_paths": 500,
                "horizon_days": 0,
            },
            {
                "weights": [1.0],
                "mean_returns": [0.0001],
                "cov_matrix": [[0.0002]],
                "n_paths": 500,
                "horizon_days": 2521,
            },
            # non-square covariance matrix
            {
                "weights": [0.5, 0.5],
                "mean_returns": [0.0001, 0.0002],
                "cov_matrix": [[0.0002, 0.0], [0.0]],
                "n_paths": 500,
                "horizon_days": 21,
            },
            # mean_returns length mismatch
            {
                "weights": [0.5, 0.5],
                "mean_returns": [0.0001],
                "cov_matrix": [[0.0002, 0.0], [0.0, 0.0002]],
                "n_paths": 500,
                "horizon_days": 21,
            },
            # negative diagonal variance
            {
                "weights": [1.0],
                "mean_returns": [0.0001],
                "cov_matrix": [[-0.0002]],
                "n_paths": 500,
                "horizon_days": 21,
            },
        ],
    )
    def test_correlated_mc_stress_bounds_validation(self, client, bad_payload):
        resp = client.post("/api/v1/analytics/stress-test/correlated-mc", json=bad_payload)
        assert resp.status_code == 422

    def test_correlated_mc_stress_rejects_nan_and_inf(self, client):
        raw_nan = '{"weights": [NaN], "mean_returns": [0.0], "cov_matrix": [[0.01]], "n_paths": 500, "horizon_days": 21}'
        resp = client.post(
            "/api/v1/analytics/stress-test/correlated-mc",
            content=raw_nan,
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 422

        raw_inf = '{"weights": [1.0], "mean_returns": [Infinity], "cov_matrix": [[0.01]], "n_paths": 500, "horizon_days": 21}'
        resp2 = client.post(
            "/api/v1/analytics/stress-test/correlated-mc",
            content=raw_inf,
            headers={"Content-Type": "application/json"},
        )
        assert resp2.status_code == 422


class TestRustFastPairsScreenEndpoint:
    def test_pairs_fast_screen_valid_and_degenerate_batch(self, client):
        rng = np.random.default_rng(42)
        n = 120
        x = np.cumsum(rng.normal(0.0, 1.0, size=n)) + 100.0
        noise = np.zeros(n)
        for i in range(1, n):
            noise[i] = 0.5 * noise[i - 1] + rng.normal(0.0, 0.3)
        y = 1.5 * x + 10.0 + noise

        payload = {
            "pairs": [
                {
                    "symbol_a": "TCS.NS",
                    "symbol_b": "INFY.NS",
                    "series_a": [float(v) for v in y],
                    "series_b": [float(v) for v in x],
                },
                {
                    "symbol_a": "CONST_A",
                    "symbol_b": "CONST_B",
                    "series_a": [50.0] * 30,
                    "series_b": [50.0] * 30,
                },
            ]
        }
        resp = client.post("/api/v1/analytics/pairs/fast-screen", json=payload)
        assert resp.status_code == 200, resp.text
        # Ensure strict JSON compliance (no NaN/Infinity tokens)
        parsed = json.loads(resp.text, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
        assert parsed["pair_count"] == 2
        assert parsed["valid_count"] == 1
        assert parsed["degenerate_count"] == 1

        valid_res = parsed["results"][0]
        assert valid_res["collinear_or_degenerate"] is False
        assert valid_res["beta"] == pytest.approx(1.5, abs=0.15)
        assert math.isfinite(valid_res["alpha"])
        assert math.isfinite(valid_res["r_squared"])
        assert math.isfinite(valid_res["adf_t_stat"])
        assert valid_res["adf_t_stat"] < -2.0
        assert len(valid_res["residuals"]) == n

        deg_res = parsed["results"][1]
        assert deg_res["collinear_or_degenerate"] is True
        assert deg_res["alpha"] is None
        assert deg_res["beta"] is None
        assert deg_res["r_squared"] is None
        assert deg_res["adf_t_stat"] is None
        assert deg_res["residuals"] == []

    def test_pairs_fast_screen_validation_rejects_bad_inputs(self, client):
        # Mismatched lengths
        r1 = client.post(
            "/api/v1/analytics/pairs/fast-screen",
            json={
                "pairs": [
                    {
                        "symbol_a": "A",
                        "symbol_b": "B",
                        "series_a": [1.0, 2.0, 3.0],
                        "series_b": [1.0, 2.0],
                    }
                ]
            },
        )
        assert r1.status_code == 422

        # NaN in series
        raw_nan = '{"pairs": [{"symbol_a": "A", "symbol_b": "B", "series_a": [1.0, NaN], "series_b": [1.0, 2.0]}]}'
        r2 = client.post(
            "/api/v1/analytics/pairs/fast-screen",
            content=raw_nan,
            headers={"Content-Type": "application/json"},
        )
        assert r2.status_code == 422


class TestRustHrpFastEndpoint:
    def test_hrp_fast_returns_normalized_weights_summing_to_one(self, client):
        payload = {
            "labels": ["LOW_VOL", "MID_VOL", "HIGH_VOL", "ALT"],
            "cov_matrix": [
                [0.010, 0.002, 0.003, 0.001],
                [0.002, 0.040, 0.015, 0.004],
                [0.003, 0.015, 0.090, 0.006],
                [0.001, 0.004, 0.006, 0.025],
            ],
        }
        resp = client.post("/api/v1/analytics/optimize/hrp-fast", json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["solver"] == "rust_hrp"
        assert data["labels"] == payload["labels"]
        weights = data["weights"]
        assert set(weights.keys()) == set(payload["labels"])
        assert all(math.isfinite(w) and w >= 0.0 for w in weights.values())
        assert sum(weights.values()) == pytest.approx(1.0, abs=1e-9)
        assert data["weight_sum"] == pytest.approx(1.0, abs=1e-9)
        # Lower variance asset should receive strictly more weight than highest variance asset
        assert weights["LOW_VOL"] > weights["HIGH_VOL"]

    def test_hrp_fast_validation_rejects_bad_inputs(self, client):
        # Non-square matrix
        r1 = client.post(
            "/api/v1/analytics/optimize/hrp-fast",
            json={"labels": ["A", "B"], "cov_matrix": [[0.01, 0.0]]},
        )
        assert r1.status_code == 422

        # Duplicate labels
        r2 = client.post(
            "/api/v1/analytics/optimize/hrp-fast",
            json={"labels": ["A", "A"], "cov_matrix": [[0.01, 0.0], [0.0, 0.01]]},
        )
        assert r2.status_code == 422

        # Negative diagonal
        r3 = client.post(
            "/api/v1/analytics/optimize/hrp-fast",
            json={"labels": ["A"], "cov_matrix": [[-0.01]]},
        )
        assert r3.status_code == 422

        # NaN entry
        raw_nan = '{"labels": ["A", "B"], "cov_matrix": [[0.01, NaN], [0.0, 0.01]]}'
        r4 = client.post(
            "/api/v1/analytics/optimize/hrp-fast",
            content=raw_nan,
            headers={"Content-Type": "application/json"},
        )
        assert r4.status_code == 422


class TestExtractedSubroutersAndBugHunt:
    def test_new_subrouters_mounted_and_reexported_without_duplicates(self):
        assert hasattr(analytics_routes, "risk_contribution_router")
        assert hasattr(analytics_routes, "cointegration_routes_router")
        assert analytics.get_risk_contribution is analytics_routes.get_risk_contribution
        assert analytics.get_cointegration_pairs is analytics_routes.get_cointegration_pairs
        assert analytics.run_correlated_monte_carlo_stress is analytics_routes.run_correlated_monte_carlo_stress
        assert analytics.screen_pairs_fast is analytics_routes.screen_pairs_fast
        assert analytics.run_hrp_fast is analytics_routes.run_hrp_fast

        schema = app.openapi()
        paths = schema["paths"]
        assert "post" in paths["/api/v1/analytics/stress-test/correlated-mc"]
        assert "post" in paths["/api/v1/analytics/pairs/fast-screen"]
        assert "post" in paths["/api/v1/analytics/optimize/hrp-fast"]
        assert "get" in paths["/api/v1/analytics/risk-contribution"]
        assert "get" in paths["/api/v1/analytics/coint"]

    def test_no_direct_datetime_now_in_analytics_routes(self):
        """All analytics sub-routers must resolve `datetime` through `_core.datetime` so clock overrides work."""
        for mod in (
            optimization_backtest,
            stress_volatility,
            factor_regime,
            risk_contribution,
            cointegration_routes,
        ):
            assert not hasattr(mod, "datetime"), (
                f"{mod.__name__} imports module-level datetime, bypassing _core.datetime clock overrides"
            )

    @pytest.mark.asyncio
    async def test_correlation_stability_clock_override_honored(self, monkeypatch):
        class FrozenDateTime(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return real_datetime(2024, 6, 15, 10, 0, 0)

        async def fake_resolve(tickers, db):
            return ["SOLO.NS"], {"SOLO.NS": 1.0}

        monkeypatch.setattr(analytics, "datetime", FrozenDateTime)
        monkeypatch.setattr(analytics, "resolve_allocation", fake_resolve)

        res = await analytics.get_correlation_stability(
            tickers="SOLO.NS", db=SimpleNamespace(), data_service=SimpleNamespace()
        )
        assert res.as_of == "2024-06-15"
