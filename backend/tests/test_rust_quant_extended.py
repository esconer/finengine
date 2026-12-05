"""Differential & edge-case tests for extended Rust quant kernels in `finengine_core`
and `app.services.rust_accel`:
- `ols_cointegration_spread`
- `rolling_factor_regression`
- `hrp_weights`
- `min_cvar_weights`
- `monte_carlo_stress_paths`

Also verifies all 18 pre-existing PyO3 exports remain intact alongside the 5 new kernels.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

import finengine_core
from app.services import rust_accel

TOL = 1e-10


EXISTING_18_EXPORTS = (
    "simulate_gbm_checkpoints",
    "simulate_gbm_checkpoints_bytes",
    "pairwise_avg_corr_bootstrap",
    "pairwise_avg_corr_bootstrap_bytes",
    "bivariate_tail_dependence_matrix",
    "bivariate_tail_dependence_matrix_bytes",
    "compute_xirr",
    "bs_price_greeks",
    "implied_volatility",
    "option_chain_greeks_batch",
    "strategy_payoff_grid",
    "ewma_volatility_series",
    "historical_var_cvar",
    "cornish_fisher_var",
    "drawdown_metrics",
    "concentration_hhi_gini",
    "stress_test_portfolio",
    "fifo_indian_tax_lots",
)

NEW_5_EXPORTS = (
    "ols_cointegration_spread",
    "rolling_factor_regression",
    "hrp_weights",
    "min_cvar_weights",
    "monte_carlo_stress_paths",
)


def test_all_23_pyo3_exports_present() -> None:
    assert rust_accel.is_rust_available() is True
    for name in EXISTING_18_EXPORTS + NEW_5_EXPORTS:
        assert hasattr(finengine_core, name), f"Missing PyO3 export: {name}"


# ---------------------------------------------------------------------------
# 1. OLS Cointegration Spread + DF AR(1) t-statistic
# ---------------------------------------------------------------------------


class TestOlsCointegrationSpread:
    def test_parity_mean_reverting_and_random_walk(self) -> None:
        rng = np.random.default_rng(12345)
        n = 120
        x = np.cumsum(rng.normal(0.0, 1.0, size=n)) + 100.0

        # Mean-reverting spread e_t = 0.2 * e_{t-1} + eps_t
        e_mr = np.zeros(n)
        for t in range(1, n):
            e_mr[t] = 0.2 * e_mr[t - 1] + rng.normal(0.0, 0.5)
        y_mr = 3.2 + 1.45 * x + e_mr

        rs = rust_accel.ols_cointegration_spread(y_mr, x)
        py = rust_accel.ols_cointegration_spread(y_mr, x, force_python=True)
        assert rs is not None and py is not None
        assert math.isclose(rs[0], py[0], rel_tol=TOL, abs_tol=TOL)
        assert math.isclose(rs[1], py[1], rel_tol=TOL, abs_tol=TOL)
        assert np.allclose(rs[2], py[2], rtol=TOL, atol=TOL)
        assert math.isclose(rs[3], py[3], rel_tol=TOL, abs_tol=TOL)
        assert math.isclose(rs[4], py[4], rel_tol=TOL, abs_tol=TOL)
        assert rs[4] < -4.0  # Strongly negative DF t-stat for stationary spread

        # Non-stationary random walk spread
        e_rw = np.cumsum(rng.normal(0.0, 0.5, size=n))
        y_rw = 3.2 + 1.45 * x + e_rw
        rs_rw = rust_accel.ols_cointegration_spread(y_rw, x)
        py_rw = rust_accel.ols_cointegration_spread(y_rw, x, force_python=True)
        assert rs_rw is not None and py_rw is not None
        assert math.isclose(rs_rw[4], py_rw[4], rel_tol=TOL, abs_tol=TOL)
        assert rs_rw[4] > rs[4]

    @pytest.mark.parametrize("force_py", [False, True])
    def test_guards_and_refusals(self, force_py: bool) -> None:
        # Too short (< 5)
        assert rust_accel.ols_cointegration_spread([1, 2, 3, 4], [1, 2, 3, 4], force_python=force_py) is None
        # Non-finite y or x
        assert (
            rust_accel.ols_cointegration_spread([1, 2, float("nan"), 4, 5], [1, 2, 3, 4, 5], force_python=force_py)
            is None
        )
        assert (
            rust_accel.ols_cointegration_spread([1, 2, 3, 4, 5], [1, float("inf"), 3, 4, 5], force_python=force_py)
            is None
        )
        # Zero-variance x
        assert (
            rust_accel.ols_cointegration_spread([1, 2, 3, 4, 5], [7.0, 7.0, 7.0, 7.0, 7.0], force_python=force_py)
            is None
        )
        # Exact collinear zero-variance spread
        assert (
            rust_accel.ols_cointegration_spread([5, 7, 9, 11, 13, 15], [1, 2, 3, 4, 5, 6], force_python=force_py)
            is None
        )
        # Length mismatch raises ValueError
        with pytest.raises(ValueError):
            rust_accel.ols_cointegration_spread([1, 2, 3, 4, 5], [1, 2, 3], force_python=force_py)


# ---------------------------------------------------------------------------
# 2. Rolling Factor Regression
# ---------------------------------------------------------------------------


class TestRollingFactorRegression:
    def test_parity_with_warmup_nan_and_degenerate_windows(self) -> None:
        rng = np.random.default_rng(2026)
        n = 80
        factor = rng.normal(0.0005, 0.015, size=n)
        port = 0.0003 + 1.15 * factor + rng.normal(0.0, 0.004, size=n)
        # Inject degenerate constant block and NaN/Inf
        factor[20:26] = 0.01
        port[40] = float("nan")
        factor[55] = float("inf")

        rs_a, rs_b, rs_r2 = rust_accel.rolling_factor_regression(port, factor, window=6)
        py_a, py_b, py_r2 = rust_accel.rolling_factor_regression(port, factor, window=6, force_python=True)

        assert np.allclose(rs_a, py_a, rtol=TOL, atol=TOL, equal_nan=True)
        assert np.allclose(rs_b, py_b, rtol=TOL, atol=TOL, equal_nan=True)
        assert np.allclose(rs_r2, py_r2, rtol=TOL, atol=TOL, equal_nan=True)

        # Warm-up indices must be NaN
        for i in range(5):
            assert math.isnan(rs_a[i]) and math.isnan(rs_b[i]) and math.isnan(rs_r2[i])
        # Constant factor window [20..25] -> index 25 must be NaN
        assert math.isnan(rs_a[25]) and math.isnan(rs_b[25]) and math.isnan(rs_r2[25])
        # NaN at index 40 contaminates windows 40..45
        for i in range(40, 46):
            assert math.isnan(rs_a[i])
        # Clean window at end is finite and near true beta
        assert math.isfinite(rs_b[-1]) and 0.5 < rs_b[-1] < 2.0

    @pytest.mark.parametrize("force_py", [False, True])
    def test_exact_noiseless_and_invalid_args(self, force_py: bool) -> None:
        x = [0.01, -0.02, 0.03, -0.01, 0.04, 0.02]
        y = [0.001 + 1.5 * v for v in x]
        a, b, r2 = rust_accel.rolling_factor_regression(y, x, window=3, force_python=force_py)
        for i in range(2, len(x)):
            assert math.isclose(a[i], 0.001, abs_tol=1e-12)
            assert math.isclose(b[i], 1.5, abs_tol=1e-12)
            assert math.isclose(r2[i], 1.0, abs_tol=1e-12)

        assert rust_accel.rolling_factor_regression([], [], window=3, force_python=force_py) == ([], [], [])
        with pytest.raises(ValueError):
            rust_accel.rolling_factor_regression(y, x, window=1, force_python=force_py)
        with pytest.raises(ValueError):
            rust_accel.rolling_factor_regression([0.1, 0.2], [0.1], window=2, force_python=force_py)


# ---------------------------------------------------------------------------
# 3. Hierarchical Risk Parity (HRP)
# ---------------------------------------------------------------------------


class TestHrpWeights:
    def test_parity_block_correlated_and_edge_cases(self) -> None:
        # 5-asset block-correlated covariance matrix
        cov = np.array(
            [
                [0.0400, 0.0320, 0.0040, 0.0020, 0.0010],
                [0.0320, 0.0400, 0.0035, 0.0020, 0.0010],
                [0.0040, 0.0035, 0.0225, 0.0135, 0.0005],
                [0.0020, 0.0020, 0.0135, 0.0144, 0.0005],
                [0.0010, 0.0010, 0.0005, 0.0005, 0.0025],
            ],
            dtype=np.float64,
        )
        rs = rust_accel.hrp_weights(cov)
        py = rust_accel.hrp_weights(cov, force_python=True)
        assert np.allclose(rs, py, rtol=TOL, atol=TOL)
        assert math.isclose(sum(rs), 1.0, abs_tol=1e-12)
        assert all(w >= 0.0 for w in rs)
        # Lowest-variance uncorrelated asset (index 4) should receive highest weight
        assert rs[4] == max(rs)

        # 1-asset and zero-variance asset
        for force_py in (False, True):
            assert rust_accel.hrp_weights([[0.09]], force_python=force_py) == [1.0]
            assert rust_accel.hrp_weights([], force_python=force_py) == []

        cov_zero = [
            [0.0, 0.0, 0.0],
            [0.0, 0.04, 0.01],
            [0.0, 0.01, 0.09],
        ]
        rs_z = rust_accel.hrp_weights(cov_zero)
        py_z = rust_accel.hrp_weights(cov_zero, force_python=True)
        assert np.allclose(rs_z, py_z, rtol=TOL, atol=TOL)
        assert all(math.isfinite(w) and w >= 0.0 for w in rs_z)
        assert math.isclose(sum(rs_z), 1.0, abs_tol=1e-12)

    @pytest.mark.parametrize("force_py", [False, True])
    def test_guards(self, force_py: bool) -> None:
        with pytest.raises(ValueError):
            rust_accel.hrp_weights([[0.01, 0.0], [0.0]], force_python=force_py)
        with pytest.raises(ValueError):
            rust_accel.hrp_weights([[float("nan")]], force_python=force_py)
        with pytest.raises(ValueError):
            rust_accel.hrp_weights([[-0.05]], force_python=force_py)


# ---------------------------------------------------------------------------
# 4. Rockafellar-Uryasev Min-CVaR Weights
# ---------------------------------------------------------------------------


class TestMinCvarWeights:
    def test_parity_optimality_and_capped_simplex(self) -> None:
        rng = np.random.default_rng(777)
        t_len = 200
        r0 = rng.normal(0.0002, 0.004, size=t_len)  # Low tail risk
        r1 = rng.normal(0.0005, 0.012, size=t_len)  # Medium risk
        r2 = rng.normal(0.0010, 0.025, size=t_len)  # High crash risk
        r2[::20] -= 0.12  # Severe crash shocks
        returns = np.column_stack([r0, r1, r2])

        rs = rust_accel.min_cvar_weights(returns, confidence=0.95, max_weight=0.60, n_iters=250)
        py = rust_accel.min_cvar_weights(returns, confidence=0.95, max_weight=0.60, n_iters=250, force_python=True)
        assert np.allclose(rs, py, rtol=1e-9, atol=1e-9)
        assert math.isclose(sum(rs), 1.0, abs_tol=1e-9)
        assert all(-1e-12 <= w <= 0.60 + 1e-9 for w in rs)
        # Should allocate strongly to the safest asset (index 0) and minimal to crash asset (index 2)
        assert rs[0] > rs[2]

        # Verify optimized CVaR strictly improves over equal-weight portfolio
        eq_port = returns @ np.array([1 / 3, 1 / 3, 1 / 3])
        opt_port = returns @ np.array(rs)
        _, eq_cvar = rust_accel.historical_var_cvar(eq_port, 0.95)
        _, opt_cvar = rust_accel.historical_var_cvar(opt_port, 0.95)
        assert opt_cvar < eq_cvar

    @pytest.mark.parametrize("force_py", [False, True])
    def test_guards(self, force_py: bool) -> None:
        ret = [[0.01, -0.02], [-0.01, 0.03], [0.005, -0.04]]
        assert rust_accel.min_cvar_weights([[0.01], [-0.02]], 0.95, 1.0, 50, force_python=force_py) == [1.0]
        assert rust_accel.min_cvar_weights(ret, 0.95, 0.8, 0, force_python=force_py) == [0.5, 0.5]

        with pytest.raises(ValueError):
            rust_accel.min_cvar_weights([], 0.95, 1.0, 10, force_python=force_py)
        with pytest.raises(ValueError):
            rust_accel.min_cvar_weights(ret, 0.95, 0.4, 10, force_python=force_py)  # Infeasible cap
        with pytest.raises(ValueError):
            rust_accel.min_cvar_weights(ret, 1.0, 1.0, 10, force_python=force_py)
        with pytest.raises(ValueError):
            rust_accel.min_cvar_weights([[float("nan"), 0.01]], 0.95, 1.0, 10, force_python=force_py)


# ---------------------------------------------------------------------------
# 5. Correlated Multi-Asset GBM Monte Carlo Stress Paths
# ---------------------------------------------------------------------------


class TestMonteCarloStressPaths:
    def test_exact_deterministic_parity_and_psd_jitter(self) -> None:
        weights = [0.5, 0.3, 0.2]
        means = [0.0004, 0.0003, 0.0002]
        # Correlated PD covariance
        cov_pd = [
            [0.00040, 0.00018, 0.00005],
            [0.00018, 0.00025, 0.00004],
            [0.00005, 0.00004, 0.00010],
        ]
        rs = rust_accel.monte_carlo_stress_paths(weights, means, cov_pd, n_paths=2000, horizon_days=21, seed=2026)
        py = rust_accel.monte_carlo_stress_paths(
            weights, means, cov_pd, n_paths=2000, horizon_days=21, seed=2026, force_python=True
        )
        assert np.allclose(rs, py, rtol=TOL, atol=TOL)

        p5, p25, p50, p75, p95, es95 = rs
        assert es95 <= p5 <= p25 <= p50 <= p75 <= p95

        # Different seed produces distinct distribution
        rs_other = rust_accel.monte_carlo_stress_paths(weights, means, cov_pd, n_paths=2000, horizon_days=21, seed=99)
        assert rs_other != rs

        # Singular rank-1 PSD covariance handled cleanly via Cholesky jitter
        cov_psd = [
            [0.0004, 0.0002],
            [0.0002, 0.0001],
        ]
        rs_psd = rust_accel.monte_carlo_stress_paths([0.6, 0.4], [0.0005, 0.0002], cov_psd, 1000, 10, 7)
        py_psd = rust_accel.monte_carlo_stress_paths(
            [0.6, 0.4], [0.0005, 0.0002], cov_psd, 1000, 10, 7, force_python=True
        )
        assert np.allclose(rs_psd, py_psd, rtol=TOL, atol=TOL)
        assert all(math.isfinite(v) for v in rs_psd)

    @pytest.mark.parametrize("force_py", [False, True])
    def test_zero_horizon_zero_vol_and_guards(self, force_py: bool) -> None:
        cov = [[0.0001]]
        assert rust_accel.monte_carlo_stress_paths([1.0], [0.001], cov, 100, 0, 1, force_python=force_py) == (
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
        )

        # Zero volatility -> deterministic exp(H * mean) - 1
        zero_vol = rust_accel.monte_carlo_stress_paths([1.0], [0.001], [[0.0]], 200, 10, 1, force_python=force_py)
        expected = math.exp(0.01) - 1.0
        for val in zero_vol:
            assert math.isclose(val, expected, abs_tol=1e-5)

        with pytest.raises(ValueError):
            rust_accel.monte_carlo_stress_paths([], [], [], 100, 10, 1, force_python=force_py)
        with pytest.raises(ValueError):
            rust_accel.monte_carlo_stress_paths([1.0], [0.001], cov, 0, 10, 1, force_python=force_py)
        with pytest.raises(ValueError):
            rust_accel.monte_carlo_stress_paths([float("nan")], [0.001], cov, 100, 10, 1, force_python=force_py)
        # Strongly negative-definite covariance rejected
        with pytest.raises(ValueError):
            rust_accel.monte_carlo_stress_paths([0.5, 0.5], [0.0, 0.0], [[1.0, 5.0], [5.0, 1.0]], 100, 5, 1, force_python=force_py)

    def test_prng_path_seeds_non_overlapping_and_rolling_sharpe_overflow_parity(self) -> None:
        # 1. Path RNG seeds must not step along the Weyl sequence (no duplicate asset shocks across paths)
        s0 = rust_accel._path_rng_seed_py(42, 0)
        s0, _ = rust_accel._splitmix64_next_py(s0)
        s0, _ = rust_accel._splitmix64_next_py(s0)
        _, p0_draw2 = rust_accel._splitmix64_next_py(s0)
        s2 = rust_accel._path_rng_seed_py(42, 2)
        _, p2_draw0 = rust_accel._splitmix64_next_py(s2)
        assert p2_draw0 != p0_draw2

        # 2. Multi-asset (n=6) uncorrelated Monte Carlo parity + close to analytical lognormal quantiles
        n = 6
        cov = np.eye(n) * 0.0002
        rs = rust_accel.monte_carlo_stress_paths([1.0 / n] * n, [0.0] * n, cov, 4000, 21, 123)
        py = rust_accel.monte_carlo_stress_paths([1.0 / n] * n, [0.0] * n, cov, 4000, 21, 123, force_python=True)
        assert np.allclose(rs, py, rtol=TOL, atol=TOL)
        # Portfolio daily sigma = sqrt(0.0002 / 6) -> 21d sigma ~ 0.02646 -> p5 ~ -0.043
        assert -0.06 < rs[0] < -0.025

        # 3. Rolling Sharpe/vol overflow must emit NaN (never 0.0 vol) and recover after window exit
        rets = [1.0e200, 0.01, -0.02, 0.03, -0.01, 0.02]
        vol_r, sr_r = rust_accel.compute_rolling_sharpe_vol(rets, 3, 0.0, 252.0)
        vol_p, sr_p = rust_accel.compute_rolling_sharpe_vol(rets, 3, 0.0, 252.0, force_python=True)
        assert math.isnan(vol_r[2]) and math.isnan(vol_p[2])
        assert math.isnan(sr_r[2]) and math.isnan(sr_p[2])
        assert np.allclose(vol_r[3:], vol_p[3:], rtol=TOL, atol=TOL)
        assert all(math.isfinite(v) and v > 0.0 for v in vol_r[3:])
