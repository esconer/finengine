"""
Differential parity tests for `finengine_core` (Rust PyO3 extension) and
`app.services.rust_accel` against FinEngine's reference Python implementations.

Asserts < 1e-12 numerical parity across all 4 compute kernels, plus exact
refusal semantics for degenerate/unmeasurable inputs and Python fallback parity.
"""

from __future__ import annotations

import math
from unittest.mock import patch

import numpy as np
import pytest
from scipy import optimize, stats

import finengine_core
from app.services import rust_accel
from app.services.analytics_engine import pairwise_average_correlation_statistics
from app.services.monte_carlo_service import TRADING_DAYS, _checkpoint_steps, _simulate_gbm
from app.services.tail_risk_service import (
    TAIL_DEPENDENCE_NON_FINITE_LEG,
    TAIL_DEPENDENCE_T_FIT_FAILED,
    TAIL_DEPENDENCE_ZERO_DISPERSION,
    TailRiskService,
)

TOL = 1e-12


# ---------------------------------------------------------------------------
# 1. simulate_gbm_checkpoints
# ---------------------------------------------------------------------------

class TestSimulateGbmCheckpointsDifferential:
    def test_parity_against_monte_carlo_service_gbm(self) -> None:
        rng = np.random.default_rng(42)
        mu_annual = 0.115
        sigma_annual = 0.235
        initial_value = 250_000.0
        horizon_years = 3.0
        steps = int(round(horizon_years * TRADING_DAYS))
        num_paths = 500
        dt = 1.0 / TRADING_DAYS
        checkpoints = _checkpoint_steps(steps)

        # Capture exact shocks drawn by _simulate_gbm by using two identical RNGs
        rng_py = np.random.default_rng(12345)
        rng_shocks = np.random.default_rng(12345)
        shocks = rng_shocks.standard_normal((num_paths, steps))

        py_paths = _simulate_gbm(
            mu_annual=mu_annual,
            sigma_annual=sigma_annual,
            initial_value=initial_value,
            horizon_years=horizon_years,
            num_paths=num_paths,
            rng=rng_py,
        )
        py_terminal = py_paths[:, -1]
        py_cp = py_paths[:, checkpoints]

        # Direct Rust binding
        rs_terminal, rs_cp = finengine_core.simulate_gbm_checkpoints(
            mu_annual,
            sigma_annual,
            initial_value,
            dt,
            steps,
            shocks.ravel().tolist(),
            num_paths,
            checkpoints,
        )
        rs_terminal_arr = np.asarray(rs_terminal, dtype=np.float64)
        rs_cp_arr = np.asarray(rs_cp, dtype=np.float64)

        assert rs_terminal_arr.shape == (num_paths,)
        assert rs_cp_arr.shape == (num_paths, len(checkpoints))

        rel_err_term = np.max(np.abs(rs_terminal_arr - py_terminal) / np.maximum(np.abs(py_terminal), 1.0))
        rel_err_cp = np.max(np.abs(rs_cp_arr - py_cp) / np.maximum(np.abs(py_cp), 1.0))
        assert rel_err_term < TOL
        assert rel_err_cp < TOL

        # Wrapper (Rust + forced Python fallback)
        w_term, w_cp = rust_accel.simulate_gbm_checkpoints(
            mu_annual, sigma_annual, initial_value, dt, steps, shocks, num_paths, checkpoints
        )
        fb_term, fb_cp = rust_accel.simulate_gbm_checkpoints(
            mu_annual, sigma_annual, initial_value, dt, steps, shocks, num_paths, checkpoints,
            force_python=True,
        )
        assert np.allclose(w_term, fb_term, rtol=TOL, atol=TOL)
        assert np.allclose(w_cp, fb_cp, rtol=TOL, atol=TOL)
        _ = rng

    def test_unsorted_duplicate_and_boundary_checkpoints(self) -> None:
        rng = np.random.default_rng(7)
        num_paths, steps = 32, 20
        shocks = rng.standard_normal((num_paths, steps))
        checkpoints = [20, 0, 5, 5, 19, 0]

        rs_term, rs_cp = rust_accel.simulate_gbm_checkpoints(
            -0.05, 0.40, 100.0, 1.0 / 252.0, steps, shocks, num_paths, checkpoints
        )
        py_term, py_cp = rust_accel.simulate_gbm_checkpoints(
            -0.05, 0.40, 100.0, 1.0 / 252.0, steps, shocks, num_paths, checkpoints,
            force_python=True,
        )
        assert np.allclose(rs_term, py_term, rtol=TOL, atol=TOL)
        assert np.allclose(rs_cp, py_cp, rtol=TOL, atol=TOL)
        # Step 0 must equal initial_value exactly
        assert np.all(rs_cp[:, 1] == 100.0)
        assert np.all(rs_cp[:, 5] == 100.0)
        # Step == steps must match terminal
        assert np.allclose(rs_cp[:, 0], rs_term, rtol=0.0, atol=0.0)

    def test_zero_paths_and_validation(self) -> None:
        t, m = finengine_core.simulate_gbm_checkpoints(0.08, 0.2, 100.0, 1 / 252, 10, [], 0, [0, 10])
        assert t == []
        assert m == []

        with pytest.raises(ValueError):
            finengine_core.simulate_gbm_checkpoints(0.08, 0.2, 100.0, 1 / 252, 10, [0.0] * 5, 1, [0, 10])
        with pytest.raises(ValueError):
            finengine_core.simulate_gbm_checkpoints(0.08, 0.2, 100.0, 1 / 252, 10, [0.0] * 10, 1, [0, 11])


# ---------------------------------------------------------------------------
# 2. pairwise_avg_corr_bootstrap
# ---------------------------------------------------------------------------

class TestPairwiseAvgCorrBootstrapDifferential:
    def test_parity_against_analytics_engine_with_missing_and_late_legs(self) -> None:
        rng = np.random.default_rng(99)
        n_rows, n_cols, n_draws = 60, 7, 150
        # Build correlated returns with NaNs (late-listed legs) and occasional +/-inf
        factor = rng.normal(0.0, 0.015, size=(n_rows, 1))
        values = 0.6 * factor + rng.normal(0.0, 0.01, size=(n_rows, n_cols))
        values[:25, 4] = np.nan  # late-listed leg
        values[10:20, 5] = np.nan
        values[3, 6] = np.inf
        values[7, 2] = -np.inf

        indices = rng.integers(0, n_rows, size=(n_draws, n_rows))

        # Build (rows, draws, cols) block expected by analytics_engine
        block = np.empty((n_rows, n_draws, n_cols), dtype=np.float64)
        for d in range(n_draws):
            block[:, d, :] = values[indices[d]]

        py_fn = pairwise_average_correlation_statistics()["avg_pairwise_correlation"]
        py_res = py_fn(block)

        rs_res = np.asarray(
            finengine_core.pairwise_avg_corr_bootstrap(
                values.ravel().tolist(),
                n_rows,
                n_cols,
                indices.ravel().tolist(),
                n_draws,
            ),
            dtype=np.float64,
        )

        assert rs_res.shape == py_res.shape == (n_draws,)
        assert np.array_equal(np.isnan(rs_res), np.isnan(py_res))
        finite = np.isfinite(py_res)
        assert finite.all()
        assert np.max(np.abs(rs_res[finite] - py_res[finite])) < TOL

        # Wrapper parity
        w_res = rust_accel.pairwise_avg_corr_bootstrap(values, indices)
        fb_res = rust_accel.pairwise_avg_corr_bootstrap(values, indices, force_python=True)
        assert np.max(np.abs(w_res - fb_res)) < TOL

    def test_degenerate_zero_usable_pairs_returns_nan(self) -> None:
        # Case A: constant series (0.004 where naive std can be ~8.67e-19)
        const_vals = np.full((20, 3), 0.004, dtype=np.float64)
        indices = np.arange(20, dtype=np.int64).reshape(1, 20)
        res_const = rust_accel.pairwise_avg_corr_bootstrap(const_vals, indices)
        assert res_const.shape == (1,)
        assert np.isnan(res_const[0])

        # Case B: overlap < 2 for every pair
        sparse = np.full((6, 3), np.nan, dtype=np.float64)
        sparse[0, 0] = 0.01
        sparse[0, 1] = 0.02
        sparse[1, 1] = -0.01
        sparse[1, 2] = 0.03
        sparse[2, 0] = 0.05
        sparse[2, 2] = -0.02
        idx_sparse = np.arange(6, dtype=np.int64).reshape(1, 6)
        res_sparse = rust_accel.pairwise_avg_corr_bootstrap(sparse, idx_sparse)
        assert np.isnan(res_sparse[0])

        # Case C: single column
        single_col = np.linspace(-0.02, 0.02, 20).reshape(20, 1)
        res_single = rust_accel.pairwise_avg_corr_bootstrap(single_col, indices)
        assert np.isnan(res_single[0])

        # Case D: zero draws
        res_empty = finengine_core.pairwise_avg_corr_bootstrap(
            const_vals.ravel().tolist(), 20, 3, [], 0
        )
        assert res_empty == []


# ---------------------------------------------------------------------------
# 3. bivariate_tail_dependence_matrix
# ---------------------------------------------------------------------------

class TestBivariateTailDependenceDifferential:
    def test_parity_against_tail_risk_service_normal_and_extreme_corr(self) -> None:
        rng = np.random.default_rng(2026)
        n_rows = 250
        f = rng.standard_t(df=4.0, size=n_rows) * 0.01
        a = f + rng.normal(0, 0.005, size=n_rows)
        b = 0.85 * f + rng.normal(0, 0.004, size=n_rows)
        c = -0.75 * f + rng.normal(0, 0.006, size=n_rows)
        d = a * 2.0 + 0.001  # rho == +1.0 -> clipped to 0.9999 -> lambda_L = 1.0
        e = -a * 1.5 - 0.002  # rho == -1.0 -> clipped to -0.9999 -> lambda_L = 0.0

        returns = np.column_stack([a, b, c, d, e])
        # Fit marginal dfs identically to TailRiskService
        marginal_dfs = [float(stats.t.fit(returns[:, k])[0]) for k in range(returns.shape[1])]

        rs_mat_flat, rs_records = finengine_core.bivariate_tail_dependence_matrix(
            returns.ravel().tolist(),
            n_rows,
            returns.shape[1],
            marginal_dfs,
        )
        rs_mat = np.asarray(rs_mat_flat, dtype=np.float64).reshape((5, 5))

        # Compare every pair against TailRiskService.calculate_bivariate_tail_dependence
        for i, j, lam_rs, rho_rs, nu_rs, reason_rs in rs_records:
            lam_py, rho_py, nu_py, reason_py = TailRiskService.calculate_bivariate_tail_dependence(
                returns[:, i],
                returns[:, j],
                marginal_df_a=marginal_dfs[i],
                marginal_df_b=marginal_dfs[j],
            )
            assert reason_rs == reason_py is None
            assert lam_rs is not None and lam_py is not None
            assert rho_rs is not None and rho_py is not None
            assert nu_rs is not None and nu_py is not None
            assert abs(rho_rs - rho_py) < TOL
            assert abs(nu_rs - nu_py) < TOL
            assert abs(lam_rs - lam_py) < TOL
            assert abs(rs_mat[i, j] - lam_py) < TOL
            assert abs(rs_mat[j, i] - lam_py) < TOL

        assert np.allclose(np.diag(rs_mat), 1.0, atol=0.0)

        # Compare wrapper Rust vs Python fallback
        w_mat, w_recs = rust_accel.bivariate_tail_dependence_matrix(returns, marginal_dfs)
        fb_mat, fb_recs = rust_accel.bivariate_tail_dependence_matrix(
            returns, marginal_dfs, force_python=True
        )
        assert np.max(np.abs(w_mat - fb_mat)) < TOL
        assert len(w_recs) == len(fb_recs)

    def test_exact_three_token_refusal_priority_and_ptp_guard(self) -> None:
        rng = np.random.default_rng(11)
        n = 120
        normal_leg = rng.normal(0.0, 0.01, size=n)
        # Constant 0.004 leg: np.std(const_leg) > 0 (~8.67e-19), but np.ptp == 0.0!
        const_leg = np.full(n, 0.004, dtype=np.float64)
        assert np.std(const_leg) > 0.0
        assert np.ptp(const_leg) == 0.0

        inf_leg = rng.normal(0.0, 0.01, size=n)
        inf_leg[15] = np.inf

        # Column 0: normal, df=5.0
        # Column 1: const_leg (0.004), df=None (tests zero_dispersion_leg > marginal_t_fit_failed)
        # Column 2: inf_leg, df=None (tests non_finite_leg > zero_dispersion_leg & marginal_t_fit_failed)
        # Column 3: normal, df=None (tests marginal_t_fit_failed)
        # Column 4: normal, df=float("nan") (non-finite df -> marginal_t_fit_failed)
        col3 = rng.normal(0.0, 0.01, size=n)
        col4 = rng.normal(0.0, 0.01, size=n)
        returns = np.column_stack([normal_leg, const_leg, inf_leg, col3, col4])
        marginal_dfs = [5.0, None, None, None, float("nan")]

        rs_mat, rs_recs = rust_accel.bivariate_tail_dependence_matrix(returns, marginal_dfs)
        rec_map = {(r["i"], r["j"]): r for r in rs_recs}

        # (0, 1): normal vs const(0.004) with df=None -> zero_dispersion_leg wins over marginal_t_fit_failed
        assert rec_map[(0, 1)]["unmeasurable_reason"] == TAIL_DEPENDENCE_ZERO_DISPERSION
        assert rec_map[(0, 1)]["lower_tail_lambda"] is None
        assert rec_map[(0, 1)]["linear_correlation"] is None
        assert np.isnan(rs_mat[0, 1]) and np.isnan(rs_mat[1, 0])

        # (1, 2): const vs inf with df=None -> non_finite_leg wins over BOTH zero_dispersion_leg & marginal_t_fit_failed
        assert rec_map[(1, 2)]["unmeasurable_reason"] == TAIL_DEPENDENCE_NON_FINITE_LEG
        assert rec_map[(1, 2)]["lower_tail_lambda"] is None
        assert np.isnan(rs_mat[1, 2])

        # (0, 2): normal vs inf -> non_finite_leg
        assert rec_map[(0, 2)]["unmeasurable_reason"] == TAIL_DEPENDENCE_NON_FINITE_LEG

        # (0, 3): normal vs normal with df=None -> marginal_t_fit_failed (rho IS measured!)
        assert rec_map[(0, 3)]["unmeasurable_reason"] == TAIL_DEPENDENCE_T_FIT_FAILED
        assert rec_map[(0, 3)]["lower_tail_lambda"] is None
        assert rec_map[(0, 3)]["linear_correlation"] is not None
        assert rec_map[(0, 3)]["degrees_of_freedom"] is None

        # (0, 4): normal vs normal with df=NaN -> marginal_t_fit_failed
        assert rec_map[(0, 4)]["unmeasurable_reason"] == TAIL_DEPENDENCE_T_FIT_FAILED

        # Cross-check every single pair against TailRiskService directly
        for (i, j), rec in rec_map.items():
            # Pass marginal_df=float("nan") when None to avoid TailRiskService refitting
            df_a = float("nan") if marginal_dfs[i] is None else marginal_dfs[i]
            df_b = float("nan") if marginal_dfs[j] is None else marginal_dfs[j]
            lam_py, rho_py, nu_py, reason_py = TailRiskService.calculate_bivariate_tail_dependence(
                returns[:, i], returns[:, j], marginal_df_a=df_a, marginal_df_b=df_b
            )
            assert rec["unmeasurable_reason"] == reason_py
            assert rec["lower_tail_lambda"] == lam_py
            if rho_py is None:
                assert rec["linear_correlation"] is None
            else:
                assert abs(rec["linear_correlation"] - rho_py) < TOL
            assert rec["degrees_of_freedom"] == nu_py

    def test_nu_clipping_and_insufficient_overlap_and_small_n(self) -> None:
        rng = np.random.default_rng(5)
        n = 80
        x = rng.normal(0, 0.01, size=n)
        y = 0.5 * x + rng.normal(0, 0.01, size=n)
        ret = np.column_stack([x, y])

        # Low nu clipped to 2.1, high nu clipped to 30.0
        for raw_dfs, expected_nu in [([1.0, 1.5], 2.1), ([50.0, 80.0], 30.0)]:
            _, recs = rust_accel.bivariate_tail_dependence_matrix(ret, raw_dfs)
            assert abs(recs[0]["degrees_of_freedom"] - expected_nu) < TOL
            lam_py, _, nu_py, _ = TailRiskService.calculate_bivariate_tail_dependence(
                x, y, marginal_df_a=raw_dfs[0], marginal_df_b=raw_dfs[1]
            )
            assert abs(recs[0]["degrees_of_freedom"] - nu_py) < TOL
            assert abs(recs[0]["lower_tail_lambda"] - lam_py) < TOL

        # Insufficient overlap (< 10 non-NaN rows) raises ValueError
        short = np.full((15, 2), np.nan, dtype=np.float64)
        short[:9, :] = rng.normal(0, 0.01, size=(9, 2))
        with pytest.raises(ValueError):
            finengine_core.bivariate_tail_dependence_matrix(short.ravel().tolist(), 15, 2, [5.0, 5.0])

        # n_cols == 0 and n_cols == 1
        m0, r0 = finengine_core.bivariate_tail_dependence_matrix([], 10, 0, [])
        assert m0 == [] and r0 == []
        m1, r1 = finengine_core.bivariate_tail_dependence_matrix([0.01] * 10, 10, 1, [5.0])
        assert m1 == [1.0] and r1 == []


# ---------------------------------------------------------------------------
# 4. compute_xirr
# ---------------------------------------------------------------------------

def _scipy_reference_xirr(amounts: list[float], day_offsets: list[float]) -> float:
    cfs = np.asarray(amounts, dtype=np.float64)
    days = np.asarray(day_offsets, dtype=np.float64)
    years = (days - days.min()) / 365.0

    def npv(r: float) -> float:
        return float(np.sum(cfs / np.power(1.0 + r, years)))

    return float(optimize.brentq(npv, -0.99999, 100.0, xtol=1e-14, rtol=1e-14))


class TestComputeXirrDifferential:
    @pytest.mark.parametrize(
        "amounts,day_offsets",
        [
            # Exact 1-year 10% gain
            ([-1000.0, 1100.0], [0.0, 365.0]),
            # Multi-tranche SIP with irregular dates
            ([-10000.0, -5000.0, -5000.0, 2500.0, 22450.0], [0.0, 92.0, 184.0, 275.0, 410.0]),
            # Deep loss (-65% annualized)
            ([-10000.0, 3500.0], [0.0, 365.0]),
            # Very high return (~250% annualized over 6 months)
            ([-1000.0, 1870.8286933869706], [0.0, 182.5]),
            # Zero return
            ([-5000.0, 2000.0, 3000.0], [10.0, 120.0, 400.0]),
            # Unsorted dates + large epoch day offsets + zero cash flow ignored
            ([14500.0, -5000.0, 0.0, -7000.0], [20400.0, 20000.0, 20100.0, 20180.0]),
        ],
    )
    def test_parity_against_scipy_brentq_and_python_fallback(
        self, amounts: list[float], day_offsets: list[float]
    ) -> None:
        expected = _scipy_reference_xirr(amounts, day_offsets)
        rs_val = finengine_core.compute_xirr(amounts, day_offsets)
        w_val = rust_accel.compute_xirr(amounts, day_offsets)
        fb_val = rust_accel.compute_xirr(amounts, day_offsets, force_python=True)

        assert rs_val is not None
        assert w_val is not None
        assert fb_val is not None
        assert abs(rs_val - expected) < TOL
        assert abs(w_val - expected) < TOL
        assert abs(fb_val - expected) < TOL

    def test_honest_refusal_cases_return_none(self) -> None:
        # All positive
        assert finengine_core.compute_xirr([100.0, 200.0], [0.0, 365.0]) is None
        # All negative
        assert finengine_core.compute_xirr([-100.0, -200.0], [0.0, 365.0]) is None
        # All zero
        assert finengine_core.compute_xirr([0.0, 0.0], [0.0, 365.0]) is None
        # Fewer than 2 cash flows
        assert finengine_core.compute_xirr([-100.0], [0.0]) is None
        assert finengine_core.compute_xirr([], []) is None
        # Fewer than 2 distinct dates (opposite signs on same date)
        assert finengine_core.compute_xirr([-100.0, 150.0], [42.0, 42.0]) is None
        # Non-finite values
        assert finengine_core.compute_xirr([-100.0, float("nan")], [0.0, 365.0]) is None
        assert finengine_core.compute_xirr([-100.0, 150.0], [0.0, float("inf")]) is None
        # Mathematically no real root: -100 + 250/(1+r) - 200/(1+r)^2 = 0 (discriminant < 0)
        assert finengine_core.compute_xirr([-100.0, 250.0, -200.0], [0.0, 365.0, 730.0]) is None
        assert rust_accel.compute_xirr([-100.0, 250.0, -200.0], [0.0, 365.0, 730.0], force_python=True) is None

        # Length mismatch raises ValueError
        with pytest.raises(ValueError):
            finengine_core.compute_xirr([-100.0, 150.0], [0.0])


# ---------------------------------------------------------------------------
# 5. Wrapper fallback behavior when extension is absent
# ---------------------------------------------------------------------------

def test_rust_accel_automatic_fallback_when_extension_missing() -> None:
    assert rust_accel.is_rust_available() is True

    with patch.object(rust_accel, "_rust_core", None), patch.object(
        rust_accel, "HAS_RUST_CORE", False
    ):
        assert rust_accel.is_rust_available() is False
        rate = rust_accel.compute_xirr([-1000.0, 1100.0], [0.0, 365.0])
        assert rate is not None and math.isclose(rate, 0.10, rel_tol=TOL, abs_tol=TOL)


# ---------------------------------------------------------------------------
# 6. FE-RUST regressions: extreme-scale corr, XIRR 1e308, fallback parity, GBM guards
# ---------------------------------------------------------------------------


def test_extreme_scale_correlation_no_overflow_or_underflow() -> None:
    base = np.array(
        [
            [1.0, 2.0, -1.0],
            [2.0, 4.0, -2.0],
            [3.0, 6.0, -3.0],
            [5.0, 10.0, -5.0],
            [8.0, 16.0, -8.0],
            [13.0, 26.0, -13.0],
            [21.0, 42.0, -21.0],
            [34.0, 68.0, -34.0],
            [55.0, 110.0, -55.0],
            [89.0, 178.0, -89.0],
        ],
        dtype=np.float64,
    )
    indices = np.arange(base.shape[0], dtype=np.int64).reshape(1, base.shape[0])
    base_rs = rust_accel.pairwise_avg_corr_bootstrap(base, indices)
    base_py = rust_accel.pairwise_avg_corr_bootstrap(base, indices, force_python=True)
    assert np.isfinite(base_rs[0])
    assert abs(base_rs[0] - base_py[0]) < TOL

    for scale in (1e80, 1e-100):
        scaled = base * scale
        rs_val = rust_accel.pairwise_avg_corr_bootstrap(scaled, indices)
        py_val = rust_accel.pairwise_avg_corr_bootstrap(scaled, indices, force_python=True)
        assert np.isfinite(rs_val[0]), f"non-finite Rust corr at scale={scale}"
        assert abs(rs_val[0] - base_rs[0]) < TOL
        assert abs(rs_val[0] - py_val[0]) < TOL

        # Tail dependence matrix at extreme scales
        _, td_rs = rust_accel.bivariate_tail_dependence_matrix(scaled[:, :2], [5.0, 5.0])
        _, td_py = rust_accel.bivariate_tail_dependence_matrix(
            scaled[:, :2], [5.0, 5.0], force_python=True
        )
        assert td_rs[0]["unmeasurable_reason"] is None
        assert td_py[0]["unmeasurable_reason"] is None
        assert abs(td_rs[0]["linear_correlation"] - 0.9999) < TOL
        assert abs(td_rs[0]["lower_tail_lambda"] - td_py[0]["lower_tail_lambda"]) < TOL


def test_xirr_extreme_scale_1e308_never_fabricates_0_1() -> None:
    amounts = [-1e308, 1.5e308]
    days = [0.0, 365.0]
    r_rs = rust_accel.compute_xirr(amounts, days)
    r_py = rust_accel.compute_xirr(amounts, days, force_python=True)
    assert r_rs is not None and math.isclose(r_rs, 0.5, rel_tol=TOL, abs_tol=TOL)
    assert r_py is not None and math.isclose(r_py, 0.5, rel_tol=TOL, abs_tol=TOL)


def test_ledger_xirr_and_analytics_corr_fallback_parity() -> None:
    from datetime import date, timedelta
    from app.services.ledger_service import _solve_xirr_rate

    d0 = date(2024, 1, 1)
    # Same-day offsetting flows must be refused on BOTH Rust and fallback paths
    offsetting = [
        (d0, 100.0),
        (d0, -100.0),
        (d0 + timedelta(days=365), 50.0),
        (d0 + timedelta(days=365), -50.0),
    ]
    assert _solve_xirr_rate(offsetting) is None
    with patch.object(rust_accel, "_rust_core", None), patch.object(
        rust_accel, "HAS_RUST_CORE", False
    ):
        assert _solve_xirr_rate(offsetting) is None
        r_huge = _solve_xirr_rate([(d0, -1e308), (d0 + timedelta(days=365), 1.5e308)])
        assert r_huge is not None and math.isclose(r_huge, 0.5, rel_tol=TOL, abs_tol=TOL)

    # Analytics pairwise correlation fallback must route through rust_accel (handles 1e80 & 1e-100)
    block = np.array([[1.0, 2.0], [2.0, 4.0], [3.0, 6.0], [5.0, 10.0]], dtype=np.float64)[
        :, None, :
    ]
    fn = pairwise_average_correlation_statistics()["avg_pairwise_correlation"]
    with patch.object(rust_accel, "_rust_core", None), patch.object(
        rust_accel, "HAS_RUST_CORE", False
    ):
        for scale in (1e80, 1e-100):
            res = fn(block * scale)
            assert np.isfinite(res[0]) and abs(res[0] - 1.0) < TOL


def test_gbm_rejects_negative_dt_and_non_finite_scalars() -> None:
    shocks = np.zeros((2, 3), dtype=np.float64)
    bad_cases = [
        (0.08, 0.2, 100.0, -0.01),
        (float("nan"), 0.2, 100.0, 0.01),
        (0.08, float("inf"), 100.0, 0.01),
        (0.08, 0.2, float("-inf"), 0.01),
        (0.08, 0.2, 100.0, float("nan")),
    ]
    for mu, sigma, init, dt in bad_cases:
        with pytest.raises(ValueError):
            rust_accel.simulate_gbm_checkpoints(mu, sigma, init, dt, 3, shocks, 2, [0, 3])
        with pytest.raises(ValueError):
            rust_accel.simulate_gbm_checkpoints(
                mu, sigma, init, dt, 3, shocks, 2, [0, 3], force_python=True
            )
