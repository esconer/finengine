"""Tests for W2-RUST-BOOTSTRAP kernels and AnalyticsEngine event-loop unblocking."""

from __future__ import annotations

import math
import threading

import numpy as np
import pandas as pd
import pytest
from scipy import stats

from app.services import rust_accel
from app.services.analytics_engine import (
    AnalyticsEngine,
    engine_risk_statistics,
    moving_block_size,
)

EXPECTED_METRICS = (
    "annual_return",
    "annual_volatility",
    "sharpe_ratio",
    "sortino_ratio",
    "hit_ratio",
    "var_95",
    "cvar_95",
    "max_drawdown",
)


def _sample_price_df(n_days: int = 90, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2025-01-01", periods=n_days)
    r_a = rng.normal(0.0006, 0.014, size=n_days)
    r_b = rng.normal(0.0003, 0.018, size=n_days)
    r_c = rng.normal(0.0005, 0.011, size=n_days)
    return pd.DataFrame(
        {
            "AAA.NS": 100.0 * np.cumprod(1.0 + r_a),
            "BBB.NS": 200.0 * np.cumprod(1.0 + r_b),
            "CCC.NS": 150.0 * np.cumprod(1.0 + r_c),
        },
        index=dates,
    )


def _assert_no_nan_in_nested(obj: object) -> None:
    if isinstance(obj, float):
        assert math.isfinite(obj), f"Non-finite float leaked: {obj!r}"
    elif isinstance(obj, dict):
        for v in obj.values():
            _assert_no_nan_in_nested(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _assert_no_nan_in_nested(v)


class TestBatchBlockBootstrapRisk:
    def test_determinism_point_parity_and_zero_nan(self) -> None:
        rng = np.random.default_rng(101)
        s1 = rng.normal(0.0007, 0.012, size=80)
        s2 = rng.normal(-0.0002, 0.020, size=60)
        rf = 0.06

        res1 = rust_accel.batch_block_bootstrap_risk(
            [s1, s2], block_size=0, n_resamples=300, risk_free_rate=rf, seed=20260925
        )
        res2 = rust_accel.batch_block_bootstrap_risk(
            [s1, s2], block_size=0, n_resamples=300, risk_free_rate=rf, seed=20260925
        )
        assert res1 == res2
        _assert_no_nan_in_nested(res1)
        assert len(res1) == 2

        # Exact point parity with engine_risk_statistics
        stat_fns = engine_risk_statistics(rf)
        for series, out in zip((s1, s2), res1):
            block = series.reshape(-1, 1, 1)
            for name in EXPECTED_METRICS:
                entry = out[name]
                expected_pt = float(np.asarray(stat_fns[name](block)).ravel()[0])
                assert entry["point"] is not None
                assert abs(entry["point"] - expected_pt) < 1e-12, name
                assert entry["finite_count"] == 300
                assert entry["se"] is not None and entry["se"] >= 0.0
                assert entry["ci_low"] is not None and entry["ci_high"] is not None
                assert entry["ci_low"] <= entry["ci_high"]

    def test_rust_and_python_fallback_parity_when_available(self) -> None:
        rng = np.random.default_rng(202)
        s1 = rng.normal(0.0004, 0.015, size=75)
        s2 = rng.normal(0.0001, 0.010, size=50)

        py_out = rust_accel.batch_block_bootstrap_risk(
            [s1, s2], block_size=4, n_resamples=250, risk_free_rate=0.05, seed=42, force_python=True
        )
        auto_out = rust_accel.batch_block_bootstrap_risk(
            [s1, s2], block_size=4, n_resamples=250, risk_free_rate=0.05, seed=42, force_python=False
        )
        assert len(py_out) == len(auto_out) == 2
        for a, b in zip(py_out, auto_out):
            for name in EXPECTED_METRICS:
                assert a[name]["finite_count"] == b[name]["finite_count"]
                for k in ("point", "se", "ci_low", "ci_high"):
                    va, vb = a[name][k], b[name][k]
                    if va is None or vb is None:
                        assert va is vb
                    else:
                        assert abs(va - vb) < 1e-10, f"{name}.{k}: {va} vs {vb}"

    def test_edge_cases_constant_short_and_invalid_rf(self) -> None:
        assert rust_accel.batch_block_bootstrap_risk([], block_size=4, n_resamples=100) == []

        with pytest.raises(ValueError):
            rust_accel.batch_block_bootstrap_risk([[0.01, -0.01, 0.02]], risk_free_rate=float("nan"))

        out = rust_accel.batch_block_bootstrap_risk(
            [[0.01], [0.005] * 40],
            block_size=4,
            n_resamples=100,
            risk_free_rate=0.05,
            seed=99,
        )
        _assert_no_nan_in_nested(out)
        assert out[0]["annual_return"]["finite_count"] == 0
        assert out[0]["annual_return"]["ci_low"] is None
        # Constant series: zero dispersion -> sharpe_ratio is unmeasurable (None)
        assert out[1]["annual_volatility"]["point"] == 0.0
        assert out[1]["sharpe_ratio"]["point"] is None
        assert out[1]["sharpe_ratio"]["ci_low"] is None

    def test_auto_block_size_matches_explicit_politis_white(self) -> None:
        rng = np.random.default_rng(303)
        s = rng.normal(0.0005, 0.012, size=64)
        b_len = moving_block_size(len(s))
        auto_res = rust_accel.batch_block_bootstrap_risk(
            [s], block_size=0, n_resamples=200, risk_free_rate=0.05, seed=77
        )
        explicit_res = rust_accel.batch_block_bootstrap_risk(
            [s], block_size=b_len, n_resamples=200, risk_free_rate=0.05, seed=77
        )
        assert auto_res == explicit_res


class TestFitStudentTDfBatch:
    def test_accuracy_vs_scipy_and_honest_refusals(self) -> None:
        rng = np.random.default_rng(555)
        s_df4 = stats.t.rvs(df=4.0, loc=0.0005, scale=0.015, size=1200, random_state=rng)
        s_df9 = stats.t.rvs(df=9.0, loc=-0.0002, scale=0.02, size=1200, random_state=rng)
        s_const = np.full(50, 0.001)
        s_short = np.array([0.01, -0.02, 0.03, -0.01, 0.02])
        s_nan = np.array([0.01, -0.02, np.nan, 0.03, -0.01, 0.02, 0.01, -0.01, 0.02, -0.02, 0.01])
        s_inf = np.array([0.01, -0.02, np.inf, 0.03, -0.01, 0.02, 0.01, -0.01, 0.02, -0.02, 0.01])

        batch = [s_df4, s_df9, s_const, s_short, s_nan, s_inf]
        fitted = rust_accel.fit_student_t_df_batch(batch)
        assert len(fitted) == 6

        ref4 = float(np.clip(stats.t.fit(s_df4)[0], 2.05, 200.0))
        ref9 = float(np.clip(stats.t.fit(s_df9)[0], 2.05, 200.0))
        assert fitted[0] is not None and abs(fitted[0] - ref4) / ref4 < 0.05
        assert fitted[1] is not None and abs(fitted[1] - ref9) / ref9 < 0.05
        assert fitted[2] is None
        assert fitted[3] is None
        assert fitted[4] is None
        assert fitted[5] is None
        assert rust_accel.fit_student_t_df_batch([]) == []


class TestAnalyticsEngineWiringAndOffload:
    def test_position_metrics_batches_bootstrap_and_preserves_schema(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine = AnalyticsEngine()
        prices = _sample_price_df(n_days=70, seed=11)
        returns = prices.pct_change(fill_method=None).iloc[1:]
        weights = {"AAA.NS": 0.4, "BBB.NS": 0.35, "CCC.NS": 0.25}

        calls: list[int] = []
        orig_fn = rust_accel.batch_block_bootstrap_risk

        def spy_batch(series_list, *args, **kwargs):
            calls.append(len(series_list))
            return orig_fn(series_list, *args, **kwargs)

        monkeypatch.setattr(rust_accel, "batch_block_bootstrap_risk", spy_batch)
        pos = engine._calculate_position_metrics(returns, weights, raw_prices=prices)

        # Single batched call for all 3 positions!
        assert calls == [3]
        assert set(pos.keys()) == {"AAA.NS", "BBB.NS", "CCC.NS"}
        for ticker, entry in pos.items():
            unc = entry["estimate_uncertainty"]
            assert unc["status"] == "computed", ticker
            for metric in ("annual_return", "annual_volatility", "sharpe_ratio", "var_95", "cvar_95", "max_drawdown"):
                m_entry = unc["estimates"][metric]
                assert m_entry["status"] == "computed", f"{ticker}.{metric}"
                assert m_entry["conf_int"] is not None
                assert m_entry["standard_error"] is not None

    @pytest.mark.asyncio
    async def test_all_eight_async_methods_offload_cpu_to_worker_thread(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine = AnalyticsEngine()
        prices = _sample_price_df(n_days=80, seed=19)
        returns_df = prices.pct_change(fill_method=None).iloc[1:]
        weights = {"AAA.NS": 0.4, "BBB.NS": 0.35, "CCC.NS": 0.25}
        benchmark = pd.Series(
            returns_df.mean(axis=1).to_numpy() * 0.9,
            index=returns_df.index,
        )
        ohlcv_map = {
            ticker: pd.DataFrame(
                {
                    "Close": prices[ticker].to_numpy(),
                    "Volume": np.full(len(prices), 500_000.0),
                },
                index=prices.index,
            )
            for ticker in prices.columns
        }

        main_tid = threading.get_ident()
        observed_tids: dict[str, int] = {}

        def _wrap_sync(name: str):
            orig = getattr(engine, name)

            def wrapped(*args, **kwargs):
                observed_tids[name] = threading.get_ident()
                return orig(*args, **kwargs)

            monkeypatch.setattr(engine, name, wrapped)

        for sync_name in (
            "_calculate_portfolio_metrics_sync",
            "_ewma_forecast",
            "_factor_exposure_analysis_sync",
            "_concentration_analysis_sync",
            "_liquidity_analysis_sync",
            "_stress_test_sync",
            "_volatility_sizing_sync",
            "_risk_scoring_sync",
        ):
            _wrap_sync(sync_name)

        # 1. calculate_portfolio_metrics
        m = await engine.calculate_portfolio_metrics(prices, weights)
        assert "annual_return" in m and "estimate_uncertainty" in m
        # 2. forecast_volatility (EWMA)
        f = await engine.forecast_volatility(returns_df["AAA.NS"], model="EWMA", horizon=5)
        assert f["model"] == "EWMA"
        # 3. factor_exposure_analysis
        fe = await engine.factor_exposure_analysis(prices, benchmark_data=benchmark, weights=weights)
        assert "portfolio" in fe
        # 4. concentration_analysis
        ca = await engine.concentration_analysis(weights)
        assert ca["n_holdings"] == 3
        # 5. liquidity_analysis
        la = await engine.liquidity_analysis(ohlcv_map)
        assert la["scored_positions"] == 3
        # 6. stress_test
        st = await engine.stress_test(prices, weights, scenario="market_crash")
        assert "portfolio_impact" in st
        # 7. volatility_sizing
        vs = await engine.volatility_sizing(prices, weights, model="EWMA", target_volatility=0.15)
        assert "recommended_weights" in vs
        # 8. risk_scoring
        rs = await engine.risk_scoring(prices, weights, benchmark_data=benchmark)
        assert "overall_score" in rs

        assert len(observed_tids) == 8
        for name, tid in observed_tids.items():
            assert tid != main_tid, f"{name} ran on event-loop thread instead of worker thread"


class TestBacktestWalkforwardPnlGuards:
    @pytest.mark.parametrize("cost_bps", [10_000.0, 15_000.0])
    def test_cost_penalty_ge_one_raises_consistently_in_rust_and_python(
        self, cost_bps: float
    ) -> None:
        returns = np.array([[0.02]], dtype=np.float64)
        target_weights = np.array([[1.0]], dtype=np.float64)
        initial_weights = np.array([0.0], dtype=np.float64)

        for force_python in (False, True):
            with pytest.raises(
                ValueError, match="non-positive/non-finite simulated wealth"
            ):
                rust_accel.backtest_walkforward_pnl(
                    returns,
                    target_weights,
                    [0],
                    cost_bps=cost_bps,
                    initial_weights=initial_weights,
                    force_python=force_python,
                )

